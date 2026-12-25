# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""VSS 6.1 S6 item 3 (spec 2026-12-07-vss-6-1-signal-alignment): P0 coolant end to end, live.

One FWE simulation with ``force_engine_overheat`` on ``CAR`` through the sim API Lambda; the
MaintenanceProcessor's catalog rule ``maintenance.coolant_critical_overheat`` (°C since VSS 6.1,
threshold 125) must write exactly one maintenance-alert row for the car, on a °C value, and no
alert before the coolant crossed the threshold.

Where things are (read 2026-12-12):
- Rule: ``cms-staging-event-catalog`` (pk ``event_id``), fields ``json_fields`` / ``threshold_operator`` /
  ``threshold_value`` / ``dtc_code`` (EventCatalogEvaluator.java parseRule ~460-480). The aligner
  writes ``threshold_value`` 125, old 257 (align_event_catalog_signals.py:300-304).
- Evaluator: Flink app ``cms-staging-flink-maintenance-processor`` (flink_stack.py:1216-1226).
- Sink: ``cms-staging-storage-maintenance-alerts`` (pk ``alertId``, GSI ``vehicleId-timestamp-index``);
  catalog alerts carry ``alertType`` = event_id, ``dtcCode`` (DTC-backed rules), ``createdDate``
  (processing ms), ``currentValue``, ``thresholdValue``, ``status`` OPEN (MaintenanceProcessor.java
  1091-1172).
- LKS coolant: ``cms-staging-lks-vehicle-state`` pk ``vin``, sk ``SIGNAL#257`` (lks_items.py;
  257 = coolant_temp, conversions-6.1.json).

Writes: only ``POST /simulation/start`` and ``POST /simulation/stop/<id>`` through the sim API.
Skipped unless ``LIVE_TESTS=1``; the ``test_helper_*`` tests are offline and always run.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from decimal import Decimal

import pytest

CAR = "MRDN0000000000009"
FORBIDDEN_CAR = "MRDN0000000000015"
assert CAR != FORBIDDEN_CAR, "MRDN0000000000015 must never be used by this test"

REGION = "us-west-2"
SIM_FN = "cms-staging-simulation-api"
SIM_TABLE = "cms-staging-simulations"
CATALOG_TABLE = "cms-staging-event-catalog"
ALERTS_TABLE = "cms-staging-storage-maintenance-alerts"
ALERTS_GSI = "vehicleId-timestamp-index"
DTC_TABLE = "cms-staging-storage-dtc-history"
LKS_TABLE = "cms-staging-lks-vehicle-state"
# Processor output per frame (vehicleId, timestamp), decoded names, VSS units since the switch; read 2026-12-14
# (review s6 c1 C1/W1): the per-frame coolant series is what tells a °C comparison from a raw °F one.
TELEMETRY_TABLE = "cms-staging-storage-telemetry"
FLINK_APP = "cms-staging-flink-maintenance-processor"
ECS_CLUSTER = "cms-staging-simulation"
FWE_AGENT_FAMILY = "cms-staging-fwe-agent"

EVENT_ID = "maintenance.coolant_critical_overheat"
COOLANT_FIELD = "coolant_temp"
COOLANT_VSS_PATH = "Vehicle.Powertrain.CombustionEngine.EngineCoolant.Temperature"
COOLANT_SIGNAL_ID = 257
THRESHOLD_C = 125.0
OLD_THRESHOLD_F = 257.0
# The simulator caps coolant at 280 °F = 137.8 °C; anything at or above this cannot be a °C reading.
MAX_PLAUSIBLE_C = 150.0

POLL_S = 15
POLL_BUDGET_S = 35 * 60
ONCE_HOLD_S = 3 * 60
HEALTHY_MARGIN_MS = 60_000
STATE_FILE = os.environ.get(
    "VSS_P0_STATE_FILE", os.path.join(tempfile.gettempdir(), "vss_p0_coolant_state.json"))
RUNNING_SIM_STATUSES = frozenset({"running", "intent_pending", "RUNNING", "starting"})

live = pytest.mark.skipif(os.environ.get("LIVE_TESTS") != "1",
                          reason="live staging test; set LIVE_TESTS=1")


# ── Pure helpers (offline-tested below) ─────────────────────────────────────

def _num(v) -> float | None:
    if v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def catalog_row_problems(row: dict | None) -> list[str]:
    """Reasons the catalog row is not the VSS 6.1 °C rule (empty list = OK)."""
    if not row:
        return [f"catalog row {EVENT_ID!r} missing"]
    problems = []
    thr = _num(row.get("threshold_value"))
    if thr is None:
        problems.append("threshold_value missing")
    elif abs(thr - OLD_THRESHOLD_F) < 0.5:
        problems.append(f"threshold_value {thr} is the old °F value (run the aligner --apply)")
    elif abs(thr - THRESHOLD_C) > 1.0:
        problems.append(f"threshold_value {thr} is not ≈{THRESHOLD_C} °C")
    if row.get("threshold_operator") not in (">", ">="):
        problems.append(f"threshold_operator {row.get('threshold_operator')!r} is not '>'")
    fields = [str(f) for f in (row.get("json_fields") or [])]
    if not any(f in (COOLANT_FIELD, COOLANT_VSS_PATH) for f in fields):
        problems.append(f"json_fields {fields} name neither {COOLANT_FIELD!r} nor {COOLANT_VSS_PATH!r}")
    if row.get("enabled") is False:
        problems.append("rule disabled")
    return problems


def judge_unit(value, threshold: float = THRESHOLD_C) -> str:
    """'celsius' for a °C overheat reading, 'fahrenheit' for a °F-looking number, 'below' if not over."""
    v = _num(value)
    if v is None:
        return "missing"
    if v >= MAX_PLAUSIBLE_C:
        return "fahrenheit"
    if v > threshold:
        return "celsius"
    return "below"


def is_coolant_alert(item: dict, dtc_code: str | None) -> bool:
    if item.get("alertType") == EVENT_ID:
        return True
    return bool(dtc_code) and item.get("dtcCode") == dtc_code


# The simulator starts a new drive's coolant at 70 °F = 21 °C (realtime_telemetry_simulator.py:635, :6535-6548).
# A frame series that starts below this is °C; raw °F would start at ~70 and pass 150 within the drive.
FIRST_FRAME_MAX_C = 50.0
# The alert's currentValue must be a frame value: within this of a hot frame near the alert.
FRAME_MATCH_C = 0.5
FRAME_LOOKBACK_MS = 10 * 60_000


def frame_series_problems(frames: list[dict], alert: dict) -> list[str]:
    """Reasons the processor's per-frame coolant series (``timestamp``, ``coolant_temp``) does not show the alert
    fired on °C values (empty = OK). Review s6 c1 C1/W1: (1) the drive's first frame is a cold °C value; (2) no
    frame is a °F-looking value; (3) the alert comes at or after the first frame above the threshold, so no healthy
    frame raised it; (4) its ``currentValue`` equals a frame above the threshold from the 10 min before it."""
    pts = sorted(((int(_num(f.get("timestamp"))), _num(f.get("coolant_temp"))) for f in frames
                  if _num(f.get("timestamp")) is not None and _num(f.get("coolant_temp")) is not None))
    if not pts:
        return ["no processor frames with coolant_temp since the start"]
    problems = []
    if pts[0][1] > FIRST_FRAME_MAX_C:
        problems.append(f"first frame coolant {pts[0][1]} > {FIRST_FRAME_MAX_C}: not a cold °C start")
    hot_f = [v for _, v in pts if v >= MAX_PLAUSIBLE_C]
    if hot_f:
        problems.append(f"{len(hot_f)} frame(s) with coolant ≥ {MAX_PLAUSIBLE_C} (°F-looking), max {max(hot_f)}")
    a_ms, cur = created_ms(alert), _num(alert.get("currentValue"))
    over = [(t, v) for t, v in pts if v > THRESHOLD_C]
    if not over:
        problems.append(f"no frame above {THRESHOLD_C} °C, yet an alert exists")
        return problems
    if a_ms is None or a_ms < over[0][0]:
        problems.append(f"alert at {a_ms} precedes the first frame above {THRESHOLD_C} °C at {over[0][0]} "
                        "(a healthy frame raised it)")
    if cur is None or not any(abs(v - cur) <= FRAME_MATCH_C and a_ms is not None
                              and a_ms - FRAME_LOOKBACK_MS <= t <= a_ms + 60_000 for t, v in over):
        problems.append(f"alert currentValue {cur} matches no frame above {THRESHOLD_C} °C before it")
    return problems


def created_ms(item: dict) -> int | None:
    v = _num(item.get("createdDate"))
    if v is None:
        v = _num(item.get("timestamp"))
    return int(v) if v is not None else None


def select_alerts(items, dtc_code: str | None, since_ms: int, until_ms: int | None = None) -> list[dict]:
    """Coolant alerts for the car created at or after since_ms (and before until_ms if given)."""
    out = []
    for it in items:
        if not is_coolant_alert(it, dtc_code):
            continue
        t = created_ms(it)
        if t is None or t < since_ms:
            continue
        if until_ms is not None and t >= until_ms:
            continue
        out.append(it)
    return sorted(out, key=lambda i: created_ms(i) or 0)


def distinct_alert_count(items) -> int:
    return len({it.get("alertId") for it in items})


def early_alerts(items, dtc_code: str | None, started_ms: int, first_alert_ms: int) -> list[dict]:
    """Alerts in [started_ms, first_alert_ms − 60 s): a healthy frame must not have raised one."""
    return select_alerts(items, dtc_code, started_ms, first_alert_ms - HEALTHY_MARGIN_MS)


def open_coolant_alerts(items, dtc_code: str | None) -> list[dict]:
    return [it for it in items if is_coolant_alert(it, dtc_code) and it.get("status") == "OPEN"]


def running_sims_for_car(rows, car: str) -> list[str]:
    out = []
    for r in rows:
        if r.get("status") not in RUNNING_SIM_STATUSES:
            continue
        cfg = r.get("config")
        try:
            cfg = json.loads(cfg) if isinstance(cfg, str) else (cfg or {})
        except ValueError:
            cfg = {}
        blob = json.dumps(cfg, default=str)
        if car in blob:
            out.append(r.get("simulationId"))
    return out


# ── Live AWS reads (each paginates; ConsistentRead where the API allows) ────

def _query_all(table, **kw) -> list[dict]:
    items = []
    while True:
        resp = table.query(**kw)
        items.extend(resp.get("Items", []))
        if not resp.get("LastEvaluatedKey"):
            return items
        kw["ExclusiveStartKey"] = resp["LastEvaluatedKey"]


def _scan_all(table, **kw) -> list[dict]:
    items = []
    while True:
        resp = table.scan(**kw)
        items.extend(resp.get("Items", []))
        if not resp.get("LastEvaluatedKey"):
            return items
        kw["ExclusiveStartKey"] = resp["LastEvaluatedKey"]


def _car_alerts(alerts_t) -> list[dict]:
    from boto3.dynamodb.conditions import Key
    # GSIs don't support ConsistentRead; the base-table key is alertId only.
    return _query_all(alerts_t, IndexName=ALERTS_GSI, KeyConditionExpression=Key("vehicleId").eq(CAR))


def _frames(tel_t, since_ms: int) -> list[dict]:
    from boto3.dynamodb.conditions import Key
    frames = _query_all(tel_t, KeyConditionExpression=Key("vehicleId").eq(CAR) & Key("timestamp").gt(since_ms),
                        ProjectionExpression="#t, coolant_temp, #s",
                        ExpressionAttributeNames={"#t": "timestamp", "#s": "source"}, ConsistentRead=True)
    return [f for f in frames if f.get("source") == "fleetwise"]


def _lks_coolant(lks_t) -> dict | None:
    return lks_t.get_item(Key={"vin": CAR, "sk": f"SIGNAL#{COOLANT_SIGNAL_ID}"},
                          ConsistentRead=True).get("Item")


def _fwe_agents_for_car(ecs) -> list[str]:
    arns, kw = [], {"cluster": ECS_CLUSTER, "family": FWE_AGENT_FAMILY, "desiredStatus": "RUNNING"}
    while True:
        resp = ecs.list_tasks(**kw)
        arns.extend(resp.get("taskArns", []))
        if not resp.get("nextToken"):
            break
        kw["nextToken"] = resp["nextToken"]
    matched = []
    for i in range(0, len(arns), 100):
        for t in ecs.describe_tasks(cluster=ECS_CLUSTER, tasks=arns[i:i + 100]).get("tasks", []):
            for c in t.get("overrides", {}).get("containerOverrides", []):
                for env in c.get("environment", []):
                    if env.get("name") == "VEHICLE_NAME" and env.get("value", "").startswith(CAR):
                        matched.append(t["taskArn"])
    return matched


def _invoke(lam, claims, method: str, path: str, body=None):
    """Same event shape as critical-events-engine run/live_check.py invoke()."""
    ev = {
        "httpMethod": method, "path": path, "resource": path,
        "headers": {}, "queryStringParameters": None, "pathParameters": None,
        "body": json.dumps(body) if body is not None else None,
        "requestContext": {"authorizer": {"claims": claims}},
    }
    r = lam.invoke(FunctionName=SIM_FN, Payload=json.dumps(ev).encode())
    p = json.loads(r["Payload"].read())
    if r.get("FunctionError"):
        return None, {"functionError": p}
    try:
        b = json.loads(p.get("body") or "{}")
    except ValueError:
        b = {"raw": p.get("body")}
    return p.get("statusCode"), b


def _show(item: dict) -> dict:
    keep = ("alertId", "vehicleId", "alertType", "dtcCode", "severity", "status", "createdDate",
            "timestamp", "currentValue", "thresholdValue", "triggerField", "triggerCondition",
            "triggerDetail")
    return {k: (float(v) if isinstance(v, Decimal) else v) for k, v in item.items() if k in keep}


# ── Live test ───────────────────────────────────────────────────────────────

@live
def test_p0_coolant_fires_once_on_converted_values():
    import boto3

    scripts_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    from script_principal import script_claims

    assert CAR != FORBIDDEN_CAR
    s = boto3.Session(region_name=REGION)
    ddb = s.resource("dynamodb")
    catalog_t, alerts_t = ddb.Table(CATALOG_TABLE), ddb.Table(ALERTS_TABLE)
    sim_t, dtc_t, lks_t = ddb.Table(SIM_TABLE), ddb.Table(DTC_TABLE), ddb.Table(LKS_TABLE)
    tel_t = ddb.Table(TELEMETRY_TABLE)
    lam, ka2, ecs = s.client("lambda"), s.client("kinesisanalyticsv2"), s.client("ecs")

    # 1. Pre-checks (read-only).
    row = catalog_t.get_item(Key={"event_id": EVENT_ID}, ConsistentRead=True).get("Item")
    problems = catalog_row_problems(row)
    assert not problems, f"catalog pre-check failed: {problems}"
    dtc_code = (row or {}).get("dtc_code") or None
    print(f"catalog: threshold={row.get('threshold_value')} op={row.get('threshold_operator')} "
          f"fields={row.get('json_fields')} dtc_code={dtc_code}")

    sims = running_sims_for_car(_scan_all(sim_t, ConsistentRead=True), CAR)
    assert not sims, f"car {CAR} already has running simulation(s) {sims}; stop them first"
    agents = _fwe_agents_for_car(ecs)
    assert not agents, (f"car {CAR} has a RUNNING FWE agent {agents}; the reuse path would drop "
                        "force_engine_overheat (live_check.py S1); stop it first")
    open_alerts = open_coolant_alerts(_car_alerts(alerts_t), dtc_code)
    assert not open_alerts, f"car {CAR} has OPEN coolant alert(s): {[_show(a) for a in open_alerts]}"
    if dtc_code:
        from boto3.dynamodb.conditions import Key
        active = [r for r in _query_all(dtc_t, KeyConditionExpression=Key("vehicleId").eq(CAR),
                                        ConsistentRead=True)
                  if r.get("status") == "ACTIVE" and r.get("code") == dtc_code]
        assert not active, (f"car {CAR} has ACTIVE {dtc_code} in dtc-history; a new activation "
                            f"would not alert (MaintenanceProcessor UPDATED path): {active}")
    status = ka2.describe_application(ApplicationName=FLINK_APP)["ApplicationDetail"]["ApplicationStatus"]
    assert status == "RUNNING", f"Flink app {FLINK_APP} is {status}, not RUNNING"

    lks0 = _lks_coolant(lks_t)
    if lks0:
        print(f"LKS coolant before start: value={lks0.get('value')} vssUnits={lks0.get('vssUnits')} "
              f"carTimeMs={lks0.get('carTimeMs')} unit_judgement={judge_unit(lks0.get('value'))}")
    else:
        print("LKS coolant before start: no SIGNAL#257 item")

    claims = script_claims("p256-vss-p0-coolant-live")
    started_ms = int(time.time() * 1000)
    sim_id = None
    skip_stop = False
    try:
        # 2. Start ONE simulation (live_check.py start_simulation body, engine_overheat).
        body = {
            "vehicles": [{"vehicleId": CAR, "vin": CAR}],
            "mode": "fwe", "trips": 1, "route_length": 60, "safety_rate": 0,
            "force_engine_overheat": True,
        }
        code, resp = _invoke(lam, claims, "POST", "/simulation/start", body)
        assert code in (200, 201, 202), f"/simulation/start failed: {code} {resp}"
        sim_id = resp.get("simulation_id") or resp.get("simulationId")
        assert sim_id, f"no simulation_id in /start response: {resp}"
        with open(STATE_FILE, "w") as fh:
            json.dump({"simulationId": sim_id, "car": CAR, "started_ms": started_ms,
                       "stop": f"POST /simulation/stop/{sim_id} via {SIM_FN}"}, fh)
        print(f"simulation started: {sim_id} (state {STATE_FILE})")

        sim_row = sim_t.get_item(Key={"simulationId": sim_id}, ConsistentRead=True).get("Item") or {}
        task_arn, agent_arn = sim_row.get("taskArn", ""), sim_row.get("agentTaskArn", "")
        if task_arn and task_arn == agent_arn:
            skip_stop = True  # /stop would stop a prior agent (live_check.py S1)
            pytest.fail(f"reuse path: taskArn == agentTaskArn {task_arn!r}; not stopping, check by hand")
        assert task_arn, f"no taskArn on simulation row {sim_id}: {sim_row}"

        # 3. Poll for the first alert.
        first = None
        lks_first = None
        deadline = time.time() + POLL_BUDGET_S
        while time.time() < deadline:
            if lks_first is None:
                lks_first = _lks_coolant(lks_t) or {}
                print(f"LKS coolant at first poll: value={lks_first.get('value')} "
                      f"vssUnits={lks_first.get('vssUnits')} judgement={judge_unit(lks_first.get('value'))} "
                      f"(expected below {THRESHOLD_C} °C)")
            found = [a for a in select_alerts(_car_alerts(alerts_t), dtc_code, started_ms)
                     if a.get("alertType") == EVENT_ID]
            if found:
                first = found[0]
                break
            time.sleep(POLL_S)
        assert first is not None, f"no {EVENT_ID} alert for {CAR} within {POLL_BUDGET_S}s"
        first_ms = created_ms(first)
        print(f"first alert after {(first_ms - started_ms) / 1000:.0f}s: {_show(first)}")

        assert judge_unit(first.get("currentValue")) == "celsius", (
            f"alert currentValue {first.get('currentValue')} is not a °C overheat reading "
            f"(> {THRESHOLD_C} and < {MAX_PLAUSIBLE_C})")
        thr = _num(first.get("thresholdValue"))
        assert thr is not None and abs(thr - THRESHOLD_C) <= 1.0, f"alert thresholdValue {thr} is not ≈{THRESHOLD_C}"

        # "Once": later frames stay hot; keep polling.
        hold_until = time.time() + ONCE_HOLD_S
        while time.time() < hold_until:
            time.sleep(POLL_S)
        found = select_alerts(_car_alerts(alerts_t), dtc_code, started_ms)
        assert distinct_alert_count(found) == 1, (
            f"expected exactly one {EVENT_ID} alert, got {distinct_alert_count(found)}: "
            f"{[_show(a) for a in found]}")

        # 4. A healthy frame doesn't.
        early = early_alerts(found, dtc_code, started_ms, first_ms)
        assert not early, f"alerts before the coolant crossed {THRESHOLD_C} °C: {[_show(a) for a in early]}"
        frames = _frames(tel_t, started_ms)
        pts = sorted((int(_num(f.get("timestamp")) or 0), _num(f.get("coolant_temp"))) for f in frames
                     if _num(f.get("coolant_temp")) is not None)
        print(f"processor frames since start: {len(pts)}; first {pts[:1]}; first over {THRESHOLD_C}: "
              f"{next(((t, v) for t, v in pts if v > THRESHOLD_C), None)}; max {max((v for _, v in pts), default=None)}")
        fp = frame_series_problems(frames, first)
        assert not fp, f"frame series check failed: {fp}"

        # 5. Keys for the architect to complete/clear the alert afterwards (no writes here).
        print(f"ALERT KEYS: table={ALERTS_TABLE} alertId={first.get('alertId')!r} "
              f"vehicleId={first.get('vehicleId')!r} dtcCode={first.get('dtcCode')!r}")
    finally:
        if sim_id and not skip_stop:
            code, resp = _invoke(lam, claims, "POST", f"/simulation/stop/{sim_id}", {})
            print(f"/simulation/stop/{sim_id}: {code} {resp}")
            code2, resp2 = _invoke(lam, claims, "GET", f"/simulation/status/{sim_id}")
            st = (resp2 or {}).get("status") or (resp2 or {}).get("state")
            print(f"/simulation/status/{sim_id}: {code2} status={st}")
            assert code in (200, 201, 202, 204), f"/simulation/stop failed: {code} {resp}"
            assert code2 == 200 and st == "stopped", f"simulation {sim_id}: status {code2} {st!r} after stop"


# ── Offline helper tests (no LIVE_TESTS needed) ─────────────────────────────

def _alert(aid, t, atype=EVENT_ID, dtc=None, status="OPEN", value=130.0):
    it = {"alertId": aid, "vehicleId": CAR, "alertType": atype, "createdDate": Decimal(t),
          "status": status, "currentValue": Decimal(str(value))}
    if dtc:
        it["dtcCode"] = dtc
    return it


def test_helper_catalog_row_problems():
    good = {"event_id": EVENT_ID, "threshold_value": Decimal("125"), "threshold_operator": ">",
            "json_fields": ["coolant_temp"]}
    assert catalog_row_problems(good) == []
    assert catalog_row_problems({**good, "json_fields": [COOLANT_VSS_PATH]}) == []
    assert any("old °F" in p for p in catalog_row_problems({**good, "threshold_value": Decimal("257")}))
    assert catalog_row_problems({**good, "threshold_value": Decimal("135")})
    assert catalog_row_problems({**good, "json_fields": ["engineTemp"]})
    assert catalog_row_problems({**good, "threshold_operator": "<"})
    assert catalog_row_problems(None)


def test_helper_judge_unit():
    assert judge_unit(Decimal("126.1")) == "celsius"
    assert judge_unit(137.8) == "celsius"
    assert judge_unit(125.0) == "below"
    assert judge_unit(90) == "below"
    assert judge_unit(257.5) == "fahrenheit"
    assert judge_unit(150.0) == "fahrenheit"
    assert judge_unit(None) == "missing"


def test_helper_select_alerts_by_code_and_window():
    items = [
        _alert("a-old", 900),                                   # before start
        _alert("a1", 2000),
        _alert("other", 2500, atype="maintenance.low_fuel"),
        _alert("d1", 3000, atype="COOLANT_X", dtc="P0217"),     # matched by DTC code
    ]
    got = [i["alertId"] for i in select_alerts(items, "P0217", 1000)]
    assert got == ["a1", "d1"]
    assert [i["alertId"] for i in select_alerts(items, None, 1000)] == ["a1"]
    assert [i["alertId"] for i in select_alerts(items, "P0217", 1000, until_ms=3000)] == ["a1"]


def test_helper_exactly_once_and_early():
    started = 1_000_000
    one = [_alert("x", started + 800_000)]
    assert distinct_alert_count(select_alerts(one, None, started)) == 1
    two = one + [_alert("y", started + 900_000)]
    assert distinct_alert_count(select_alerts(two, None, started)) == 2
    first = started + 800_000
    assert early_alerts(one, None, started, first) == []
    early = one + [_alert("e", started + 100_000)]
    assert [i["alertId"] for i in early_alerts(early, None, started, first)] == ["e"]
    near = one + [_alert("n", first - 30_000)]   # within the 60 s margin: not "early"
    assert early_alerts(near, None, started, first) == []


def test_helper_open_alerts_and_running_sims():
    items = [_alert("o", 1, status="OPEN"), _alert("c", 2, status="COMPLETED"),
             _alert("f", 3, atype="maintenance.low_fuel")]
    assert [i["alertId"] for i in open_coolant_alerts(items, None)] == ["o"]
    rows = [
        {"simulationId": "s1", "status": "running",
         "config": json.dumps({"vehicles": [{"vehicleId": CAR}]})},
        {"simulationId": "s2", "status": "stopped",
         "config": json.dumps({"vehicles": [{"vehicleId": CAR}]})},
        {"simulationId": "s3", "status": "running",
         "config": json.dumps({"vehicles": [{"vehicleId": "MRDAZ01S0RC0170H0"}]})},
    ]
    assert running_sims_for_car(rows, CAR) == ["s1"]


def _frame(t, v):
    return {"timestamp": Decimal(t), "coolant_temp": Decimal(str(v))}


def test_helper_frame_series_c_path_ok():
    frames = [_frame(1000 + i * 30_000, 21 + i * 2.0) for i in range(60)]   # 21 °C → 139 °C
    over = next(f for f in frames if float(f["coolant_temp"]) > THRESHOLD_C)
    alert = _alert("a", int(over["timestamp"]) + 5_000, value=float(over["coolant_temp"]))
    assert frame_series_problems(frames, alert) == []


def test_helper_frame_series_raw_f_path_fails():
    # Unconverted: frames carry °F (70 → 280); the rule fires at ~127 after ~4 min. Must fail (review s6 c1 C1).
    frames = [_frame(1000 + i * 15_000, 70 + i * 3.25) for i in range(60)]
    over = next(f for f in frames if float(f["coolant_temp"]) > THRESHOLD_C)
    alert = _alert("a", int(over["timestamp"]) + 5_000, value=float(over["coolant_temp"]))
    probs = frame_series_problems(frames, alert)
    assert any("cold °C start" in p for p in probs) and any("°F-looking" in p for p in probs)


def test_helper_frame_series_early_alert_fails():
    frames = [_frame(1000 + i * 30_000, 21 + i * 2.0) for i in range(60)]
    alert = _alert("a", 1000 + 10 * 30_000, value=41.0)                       # while frames were ~41 °C
    probs = frame_series_problems(frames, alert)
    assert any("healthy frame" in p for p in probs) and any("matches no frame" in p for p in probs)
    assert frame_series_problems([], alert)


def test_helper_frame_series_lookback_window():
    frames = [_frame(1000 + i * 30_000, 21 + i * 2.0) for i in range(60)]
    over = [f for f in frames if float(f["coolant_temp"]) > THRESHOLD_C]
    alert_ms = int(over[0]["timestamp"]) + 5_000
    late = over[5]                                            # 150 s after the alert: outside the window
    alert = _alert("a", alert_ms, value=float(late["coolant_temp"]))
    assert any("matches no frame" in p for p in frame_series_problems(frames, alert))
