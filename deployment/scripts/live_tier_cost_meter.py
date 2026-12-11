# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Live-tier cost meter — reads plan-store items and computes a period cost estimate.

Usage (read-only: reads DynamoDB, ECS, Secrets Manager, EventBridge Scheduler and
Cost Explorer; writes nothing). Dates are UTC; the period must start no more than 13
days ago and end no later than tomorrow::

    python live_tier_cost_meter.py --stage staging --period-start <7 days ago> \\
        --period-end <today> --step 25

``--step`` selects the CEILING_USD budget tier.  The meter always installs the
read-only guard before creating any boto3 client, so a mutating call is an
immediate error rather than a silent accident.
"""
from __future__ import annotations

import argparse
import sys
from datetime import date, datetime, timedelta, timezone

import boto3

# Guard import — resolve from repo root via conftest sys.path additions, or directly
# when invoked as a script with deployment/ on the path.
import readonly_guard  # type: ignore[import]
from simulation.live_tier.plan_store import query_items, read_roster  # type: ignore[import]

# ──────────────────────────────────────────────────────────────────────────────
# Budget ceilings keyed by --step value
# ──────────────────────────────────────────────────────────────────────────────
CEILING_USD: dict[int, int | None] = {
    25: 200,
    50: 400,
    100: 750,
    200: 1500,
}


# ──────────────────────────────────────────────────────────────────────────────
# Session factory — the ONLY place boto3 clients are created
# ──────────────────────────────────────────────────────────────────────────────
def make_session(region: str) -> boto3.Session:
    return boto3.Session(region_name=region)


# ──────────────────────────────────────────────────────────────────────────────
# Argument parsing
# ──────────────────────────────────────────────────────────────────────────────
def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Estimate live-tier AWS cost for a calendar period."
    )
    p.add_argument("--stage", default="staging", help="Deployment stage (default: staging)")
    p.add_argument("--region", default="us-west-2", help="AWS region (default: us-west-2)")
    p.add_argument(
        "--period-start",
        required=True,
        metavar="YYYY-MM-DD",
        help="First date of the period (inclusive)",
    )
    p.add_argument(
        "--period-end",
        required=True,
        metavar="YYYY-MM-DD",
        help="Last date of the period (exclusive)",
    )
    p.add_argument(
        "--step",
        type=int,
        choices=list(CEILING_USD),
        default=25,
        help="Budget step / ceiling tier (default: 25)",
    )
    return p


# ──────────────────────────────────────────────────────────────────────────────
# Pricing constants
# Each constant carries a 'verify before a gate' reminder and a source page.
# All prices are USD.  Verify at https://aws.amazon.com/fargate/pricing/ etc.
# before any budget gate uses these figures.
# ──────────────────────────────────────────────────────────────────────────────

# Fargate ARM — us-west-2 Linux/ARM64 on-demand (verify before a gate)
# Source: https://aws.amazon.com/fargate/pricing/
FARGATE_VCPU_HR: float = 0.03238   # per vCPU-hour
FARGATE_GB_HR: float = 0.00356     # per GB-hour

# Our task spec: 0.5 vCPU / 1 GB — precomputed per-hour cost
FARGATE_TASK_HR: float = FARGATE_VCPU_HR * 0.5 + FARGATE_GB_HR * 1.0

# t4g.medium on-demand (us-west-2) used for FWE agent host (verify before a gate)
# Source: https://aws.amazon.com/ec2/pricing/on-demand/
T4G_MEDIUM_HR: float = 0.0336

# IoT Core — messaging tier (verify before a gate)
# Source: https://aws.amazon.com/iot-core/pricing/
# First 1 B msgs/mo: $1.00 / million; 5-byte rule adds $0.15/million
IOT_PER_MILLION: float = 1.15      # combined rules + messaging

# Secrets Manager — per secret per month (verify before a gate)
# Source: https://aws.amazon.com/secrets-manager/pricing/
SECRETS_PER_SECRET_MONTH: float = 0.40

# DynamoDB on-demand — per million write request units (verify before a gate)
# Source: https://aws.amazon.com/dynamodb/pricing/on-demand/
DYNAMO_PER_MILLION_WRU: float = 1.25
# CE cross-check tolerance: flag when CE tagged ECS/Fargate exceeds the meter's
# Fargate line by more than this fraction AND more than this absolute amount.
# L6: live mqtt_direct tasks run beyond plan, so CE > meter is the alarming direction.
CE_FARGATE_TOLERANCE_PCT: float = 0.25   # 25 %  (verify before a gate)
CE_FARGATE_TOLERANCE_ABS: float = 1.00   # $1.00 (verify before a gate)
# ──────────────────────────────────────────────────────────────────────────────
# totals() — pure function, no AWS calls
# ──────────────────────────────────────────────────────────────────────────────

def _drive_minutes(item: dict) -> float:
    """Billable minutes for a single drive item (STARTED or DONE only)."""
    if item.get("status") not in ("STARTED", "DONE"):
        return 0.0
    start = item.get("startedAt") or item.get("startAt") or ""
    end = item.get("doneAt") or item.get("endAt") or ""
    if not start or not end:
        return 0.0
    from datetime import datetime, timezone
    try:
        t0 = datetime.fromisoformat(start.replace("Z", "+00:00"))
        t1 = datetime.fromisoformat(end.replace("Z", "+00:00"))
        return max(0.0, (t1 - t0).total_seconds() / 60.0)
    except ValueError:
        return 0.0


#: Agent item statuses that mean the agent ran. The dispatcher marks an agent item
#: DONE when it starts the agent and STOPPED once it has stopped it at the window's
#: end (dispatcher._TERMINAL), so a finished per-drive window reads STOPPED.
_BILLED_AGENT_STATUSES = frozenset({"DONE", "STOPPED"})


def _agent_window(item: dict):
    """(start, end) datetimes of an agent item's planned window, or None."""
    start = item.get("startAt") or ""
    end = item.get("endAt") or ""
    if not start or not end:
        return None
    from datetime import datetime
    try:
        t0 = datetime.fromisoformat(start.replace("Z", "+00:00"))
        t1 = datetime.fromisoformat(end.replace("Z", "+00:00"))
    except ValueError:
        return None
    return (t0, t1) if t1 >= t0 else None


def _agent_plan_minutes(item: dict) -> float:
    """Billable minutes for an agent item from its planned startAt..endAt window.

    Since task 5.3 the planner writes one agent item per per-drive agent window
    (agentStartAt..agentStopAt, a car's overlapping windows merged), not one all-day
    item per car. Dispatcher claims and finishes an agent item in the same run with
    the same now_iso, so startedAt == doneAt and the span is 0.  Bill the planned
    window (startAt..endAt) instead, for DONE (running) and STOPPED (finished) items.
    """
    if item.get("status") not in _BILLED_AGENT_STATUSES:
        return 0.0
    window = _agent_window(item)
    if window is None:
        return 0.0
    return max(0.0, (window[1] - window[0]).total_seconds() / 60.0)


def _peak_concurrent_agents(items: list[dict]) -> int:
    """Most billed agent windows running at one instant (a window ending at t
    doesn't overlap one starting at t). An item with no readable window counts
    as running all of its plan date, which is the pre-5.3 all-day shape."""
    events: list = []
    for item in items:
        window = _agent_window(item)
        if window is None:
            pd = item.get("planDate", "")
            window = _agent_window({"startAt": f"{pd}T00:00:00Z",
                                    "endAt": f"{pd}T23:59:59Z"}) if pd else None
            if window is None:
                continue
        events.append((window[0], 1))
        events.append((window[1], -1))
    events.sort(key=lambda e: (e[0], e[1]))   # ends (-1) before starts (+1) at a tie
    running = peak = 0
    for _t, step in events:
        running += step
        peak = max(peak, running)
    return peak


def totals(items: list[dict], roster: list[dict], days: int) -> dict:
    """Compute period cost from plan items and the roster.

    Item kinds:
    - ``kind == "drive"``, ``mode == "mqtt_direct"`` → Fargate task + IoT direct + Secrets
    - ``kind == "agent"`` (DONE or STOPPED), one per per-drive agent window since task
      5.3 → IoT agent + DynamoDB over the window; FWE host (1 host per 3 agents running
      at once on that plan date)
    - ``kind == "drive"``, ``mode == "fwe"`` → nothing extra (the agent window bills it)

    Returns a dict with per-line cost entries and:
    - ``period_total`` (float) – sum of all lines in USD
    - ``run_rate_30d`` (float) – projected 30-day cost
    - ``lines`` (list[dict]) – per-service breakdown
    """
    mqtt_minutes = 0.0
    agent_minutes = 0.0

    for item in items:
        kind = item.get("kind", "")
        mode = item.get("mode", "")
        if kind == "drive" and mode == "mqtt_direct":
            mqtt_minutes += _drive_minutes(item)
        elif kind == "agent":
            agent_minutes += _agent_plan_minutes(item)

    mqtt_hours = mqtt_minutes / 60.0
    agent_hours = agent_minutes / 60.0

    # Fargate: only mqtt_direct drives — FWE agent and FWE simulator tasks run on
    # the EC2 capacity provider, not Fargate (simulation_lambda.py:2487, 2627, 3404).
    fargate_cost = mqtt_hours * FARGATE_TASK_HR

    # FWE host: hosts run 24 h/day regardless (D10 U3); 1 t4g.medium per 3 agents
    # running at once. Since task 5.3 agents run only around drives (spec § D8), so a
    # car has several agent items a day: the host count per plan date comes from the
    # PEAK number of billed agent windows overlapping, not from the item count (which
    # would bill a car with 4 drives as 4 vehicles). For pre-5.3 all-day items the peak
    # equals the count, as before. Dispatcher writes startedAt==doneAt, so the windows
    # come from the plan, not the live roster.
    # Clamp to ASG bounds: min(3, max(1, ceil(n/3))).  Dates with no agent items
    # still run 1 host (FweASG min_capacity=1, simulation_stack.py:704-705).
    from collections import defaultdict
    agents_by_date: dict[str, list[dict]] = defaultdict(list)
    for item in items:
        if item.get("kind") == "agent" and item.get("status") in _BILLED_AGENT_STATUSES:
            pd = item.get("planDate", "")
            if pd:
                agents_by_date[pd].append(item)
    fwe_by_date = {pd: _peak_concurrent_agents(its) for pd, its in agents_by_date.items()}

    fwe_host_hours = 0.0
    for n in fwe_by_date.values():
        hosts = min(3, max(1, -(-n // 3)))  # ceil(n/3) clamped to [1, 3]
        fwe_host_hours += hosts * 24.0
    # Remaining days (no agent items): ASG floor of 1 host
    remaining_days = max(0, days - len(fwe_by_date))
    fwe_host_hours += remaining_days * 1 * 24.0
    fwe_cost = fwe_host_hours * T4G_MEDIUM_HR

    # IoT: 3.75 msgs/min per mqtt_direct minute + 12 msgs/min per agent minute
    iot_messages = mqtt_minutes * 3.75 + agent_minutes * 12.0
    iot_cost = (iot_messages / 1_000_000.0) * IOT_PER_MILLION

    # Secrets Manager: MQTT-direct roster vehicles × days/30
    mqtt_direct_vehicles = len([r for r in roster if r.get("mode") == "mqtt_direct"])
    secrets_cost = mqtt_direct_vehicles * (days / 30.0) * SECRETS_PER_SECRET_MONTH

    # DynamoDB: 4 WRU/connected-minute + 1 WRU/item
    total_minutes = mqtt_minutes + agent_minutes
    wrus = total_minutes * 4.0 + len(items)
    dynamo_cost = (wrus / 1_000_000.0) * DYNAMO_PER_MILLION_WRU

    lines = [
        {"service": "fargate",  "usd": round(fargate_cost, 6)},
        {"service": "fwe_host", "usd": round(fwe_cost, 6)},
        {"service": "iot",      "usd": round(iot_cost, 6)},
        {"service": "secrets",  "usd": round(secrets_cost, 6)},
        {"service": "dynamodb", "usd": round(dynamo_cost, 6)},
    ]
    period_total = sum(ln["usd"] for ln in lines)
    run_rate = period_total * 30.0 / days if days > 0 else 0.0

    return {
        "lines": lines,
        "period_total": round(period_total, 6),
        "run_rate_30d": round(run_rate, 6),
    }


# ──────────────────────────────────────────────────────────────────────────────
# check_tags() — verify live-tier resources carry cms:tier=live
# ──────────────────────────────────────────────────────────────────────────────


def check_tags(
    session,
    *,
    stage: str,
    roster: list[dict],
    items: list[dict],
) -> list[str]:
    """Return tag problems; an empty list means every checked resource is tagged.

    ``REFUSED: ...`` stops the report. ``UNVERIFIED: ...`` (a plan task ARN past ECS's
    stopped-task retention, so its tags can't be read) is reported and the report goes on.
    """
    problems: list[str] = []

    # ── ECS running tasks ──────────────────────────────────────────────────────
    ecs = session.client("ecs")
    cluster = f"cms-{stage}-simulation"
    task_arns: list[str] = []
    kw: dict = {"cluster": cluster}
    while True:
        page = ecs.list_tasks(**kw)
        task_arns.extend(page.get("taskArns", []))
        tok = page.get("nextToken")
        if not tok:
            break
        kw["nextToken"] = tok
    live_arns = {item.get("taskArn") for item in items if item.get("taskArn")}
    sim_groups = {
        f"sim:{r.get('vin') or r.get('vehicleId')}"
        for r in roster
        if r.get("vin") or r.get("vehicleId")
    }
    for i in range(0, len(task_arns), 100):
        resp = ecs.describe_tasks(
            cluster=cluster, tasks=task_arns[i:i + 100], include=["TAGS"]
        )
        for task in resp.get("tasks", []):
            if task.get("lastStatus") != "RUNNING":
                continue
            arn = task.get("taskArn", "")
            if task.get("group", "") not in sim_groups and arn not in live_arns:
                continue
            tag_map = {t["key"]: t["value"] for t in task.get("tags", [])}
            if tag_map.get("cms:tier") != "live":
                problems.append(f"REFUSED: {arn} lacks cms:tier=live")

    # Also describe any live-plan ARNs not covered by list_tasks (e.g. stopped tasks).
    remaining_live_arns = live_arns - set(task_arns)
    remaining_list = list(remaining_live_arns)
    for i in range(0, len(remaining_list), 100):
        resp = ecs.describe_tasks(
            cluster=cluster, tasks=remaining_list[i:i + 100], include=["TAGS"]
        )
        for task in resp.get("tasks", []):
            arn = task.get("taskArn", "")
            tag_map = {t["key"]: t["value"] for t in task.get("tags", [])}
            if tag_map.get("cms:tier") != "live":
                problems.append(f"REFUSED: {arn} lacks cms:tier=live")
        # Plan ARNs past ECS retention come back as failures with reason MISSING.
        # Their tags can't be read (they were tagged at the start path), so they are
        # reported as UNVERIFIED rather than passed silently; main() counts and lists
        # them and goes on. Anything else check_tags returns stops the report.
        for failure in resp.get("failures", []):
            if failure.get("reason") == "MISSING":
                arn = failure.get("arn", "")
                if arn in live_arns:
                    problems.append(
                        f"UNVERIFIED: {arn} stopped beyond ECS retention"
                    )

    # ── Secrets Manager (MQTT-direct roster vehicles) ──────────────────────────
    sm = session.client("secretsmanager")
    for entry in roster:
        # Only a certificate the roster minted is the live tier's, and only it is tagged
        # (the roster never tags a certificate that predates it or that it cannot prove
        # it minted, review c4). A pre-existing secret is not the tier's cost to check.
        if entry.get("mode") != "mqtt_direct" or entry.get("mintedByRoster") is not True:
            continue
        vid = entry.get("vehicleId") or entry.get("vin", "")
        secret_id = f"cms/{stage}/vehicle-cert/{vid}"
        try:
            resp = sm.describe_secret(SecretId=secret_id)
            tag_map = {t["Key"]: t["Value"] for t in resp.get("Tags", [])}
            if tag_map.get("cms:tier") != "live":
                problems.append(f"REFUSED: {secret_id} lacks cms:tier=live")
        except sm.exceptions.ResourceNotFoundException:
            problems.append(f"REFUSED: {secret_id} lacks cms:tier=live")

    # ── EventBridge Scheduler group ────────────────────────────────────────────
    sched = session.client("scheduler")
    sched_group = f"cms-{stage}-live-tier"
    try:
        resp = sched.get_schedule_group(Name=sched_group)
        grp_arn = resp.get("Arn", sched_group)
        tag_resp = sched.list_tags_for_resource(ResourceArn=grp_arn)
        tag_map = {t["Key"]: t["Value"] for t in tag_resp.get("Tags", [])}
        if tag_map.get("cms:tier") != "live":
            problems.append(f"REFUSED: {grp_arn} lacks cms:tier=live")
    except Exception:
        problems.append(f"REFUSED: {sched_group} lacks cms:tier=live")

    return problems


# ──────────────────────────────────────────────────────────────────────────────
# query_cost_explorer() + print_ce_results() — real AWS Cost Explorer spend
# ──────────────────────────────────────────────────────────────────────────────

def query_cost_explorer(
    session,
    *,
    start: str,
    end: str,
    granularity: str = "DAILY",
) -> dict:
    """Query CE unfiltered and cms:tier=live-filtered; follow NextPageToken.

    Returns keys: ``all``, ``tagged`` ({label: float}),
    ``meter_total``, ``tagged_sum``, ``gap``, ``tag_active``.
    """
    ce = session.client("ce", region_name="us-east-1")
    _LABEL = {
        "Amazon Elastic Container Service": "ECS/Fargate",
        "AWS Fargate":                       "ECS/Fargate",
        "Amazon Elastic Compute Cloud - Compute": "EC2",
        "AWS IoT":                           "IoT",
        "AWS Secrets Manager":               "Secrets Manager",
        "Amazon DynamoDB":                   "DynamoDB",
    }

    def _collect(filter_=None):
        kw: dict = {
            "TimePeriod": {"Start": start, "End": end},
            "Granularity": granularity,
            "Metrics": ["UnblendedCost"],
            "GroupBy": [{"Type": "DIMENSION", "Key": "SERVICE"}],
        }
        if filter_ is not None:
            kw["Filter"] = filter_
        totals_: dict[str, float] = {}
        while True:
            resp = ce.get_cost_and_usage(**kw)
            for period in resp.get("ResultsByTime", []):
                for group in period.get("Groups", []):
                    svc = group["Keys"][0]
                    amt = float(group["Metrics"]["UnblendedCost"]["Amount"])
                    lbl = _LABEL.get(svc, svc)
                    totals_[lbl] = totals_.get(lbl, 0.0) + amt
            token = resp.get("NextPageToken")
            if not token:
                break
            kw["NextPageToken"] = token
        return totals_

    all_ = _collect()
    tagged_ = _collect({"Tags": {"Key": "cms:tier", "Values": ["live"]}})
    labels = list(dict.fromkeys(_LABEL.values()))
    meter_total = sum(all_.get(lbl, 0.0) for lbl in labels)
    tagged_sum = sum(tagged_.get(lbl, 0.0) for lbl in labels)
    return {
        "all": all_, "tagged": tagged_,
        "meter_total": meter_total, "tagged_sum": tagged_sum,
        "gap": meter_total - tagged_sum,
        "tag_active": tagged_sum > 0.0,
    }


def print_ce_results(result: dict, meter_lines: list[dict] | None = None,
                     period_total: float | None = None) -> None:
    """Print per-service CE breakdown and (when meter_lines supplied) the meter vs CE gap.

    ``period_total`` — when provided, this is the meter's own ``period_total`` and is
    printed in the METER column of the TOTAL row.  When omitted, ``result['meter_total']``
    (CE's unfiltered sum) is used as a fallback.  Always pass ``period_total`` from
    ``totals()`` so the TOTAL row reflects what the meter actually computed.
    """
    _METER_TO_CE: dict[str, str] = {
        "fargate":  "ECS/Fargate",
        "fwe_host": "EC2",
        "iot":      "IoT",
        "secrets":  "Secrets Manager",
        "dynamodb": "DynamoDB",
    }
    labels = ["ECS/Fargate", "EC2", "IoT", "Secrets Manager", "DynamoDB"]
    if meter_lines is not None:
        meter_by_ce: dict[str, float] = {
            _METER_TO_CE[ln["service"]]: ln["usd"]
            for ln in meter_lines
            if ln["service"] in _METER_TO_CE
        }
        total_row_meter = period_total if period_total is not None else result["meter_total"]
        print(f"\n  {'SERVICE':<20}  {'METER':>12}  {'CE (tagged)':>12}  {'GAP (M−CE)':>12}")
        for lbl in labels:
            m_val = meter_by_ce.get(lbl, 0.0)
            t_val = result["tagged"].get(lbl, 0.0)
            if lbl == "EC2":
                # FWE ASG instances carry no cms:tier=live tag; CE-tagged EC2 is always $0.
                # Printing a gap here is misleading — flag it as not tag-attributable instead.
                print(f"  {lbl:<20}  ${m_val:>11.4f}  {'(not tag-attributable)':>24}")
            else:
                gap = m_val - t_val
                print(f"  {lbl:<20}  ${m_val:>11.4f}  ${t_val:>11.4f}  ${gap:>+11.4f}")
        print(f"  {'METER TOTAL':<20}  ${total_row_meter:>11.4f}  "
              f"${result['tagged_sum']:>11.4f}")
    else:
        print(f"\n  {'SERVICE':<20}  {'UNFILTERED':>12}  {'TAGGED':>12}")
        for lbl in labels:
            u = result["all"].get(lbl, 0.0)
            t = result["tagged"].get(lbl, 0.0)
            print(f"  {lbl:<20}  ${u:>11.4f}  ${t:>11.4f}")
        print(f"  {'METER TOTAL':<20}  ${result['meter_total']:>11.4f}  "
              f"${result['tagged_sum']:>11.4f}")
        print(f"  {'GAP (unf-tagged)':<20}  ${result['gap']:>11.4f}")
    if not result["tag_active"]:
        print(
            "  NOTE: tag-filtered total is $0.00"
            " — cms:tier=live may not be activated as a cost-allocation tag"
        )


def _utc_today() -> date:
    """Today in UTC: plan dates and the plan items' 14-day TTL are UTC."""
    return datetime.now(timezone.utc).date()


def main(argv: list[str] | None = None) -> int:
    readonly_guard.install_process_guard()
    args = _build_parser().parse_args(argv)

    # Validate period bounds before creating any clients (W1)
    start = date.fromisoformat(args.period_start)
    end = date.fromisoformat(args.period_end)
    days = (end - start).days
    if days <= 0:
        print("ERROR: period-end must be after period-start", file=sys.stderr)
        return 1
    today = _utc_today()
    if end > today + timedelta(days=1):
        print(
            f"ERROR: period-end {args.period_end} is after tomorrow (UTC);"
            " a period can end no later than tomorrow (today's drives may still be pending)",
            file=sys.stderr,
        )
        return 2
    if start < today - timedelta(days=13):
        print(
            f"ERROR: period-start {args.period_start} is older than 13 days;"
            " plan items expire after the 14-day TTL and cannot be measured",
            file=sys.stderr,
        )
        return 2

    session = make_session(args.region)
    ddb = session.resource("dynamodb", region_name=args.region)
    table_name = f"cms-{args.stage}-storage-live-plan"
    table = ddb.Table(table_name)

    # Collect items across every date in [period_start, period_end)
    all_items: list[dict] = []
    d = start
    while d < end:
        all_items.extend(query_items(table, d.isoformat()))
        d += timedelta(days=1)

    roster = read_roster(table)

    problems = check_tags(session, stage=args.stage, roster=roster, items=all_items)
    # Fail closed: everything except UNVERIFIED (a task past ECS's stopped-task
    # retention, tagged at the start path) stops the report before any dollar figure.
    unverified = [p for p in problems if p.startswith("UNVERIFIED: ")]
    refused = [p for p in problems if not p.startswith("UNVERIFIED: ")]
    if refused:
        for p in refused:
            print(p)
        return 2
    if unverified:
        print(f"  UNVERIFIED    {len(unverified)} plan ARN(s) past ECS stopped-task retention")
        for p in unverified:
            print(p)

    result = totals(all_items, roster, days)

    ceiling = CEILING_USD[args.step]
    for ln in result["lines"]:
        print(f"  {ln['service']:12s}  ${ln['usd']:.4f}")
    print(f"  {'TOTAL':12s}  ${result['period_total']:.4f}  ({days} days)")
    print(f"  {'RUN RATE':12s}  ${result['run_rate_30d']:.4f}/30d")
    if ceiling is not None:
        verdict = "OK" if result["run_rate_30d"] <= ceiling else "OVER CEILING"
        print(f"  {'CEILING':12s}  ${ceiling}  → {verdict}")

    ce_result = query_cost_explorer(
        session, start=args.period_start, end=args.period_end
    )
    print_ce_results(ce_result, meter_lines=result["lines"],
                     period_total=result["period_total"])

    # ── Fargate cross-check (L6 meter half / N1) ─────────────────────────────
    # CE tagged ECS/Fargate should not materially exceed the meter's Fargate line.
    # When it does, live tasks are running far beyond their planned duration (L6).
    # When CE tagged is $0 but the meter is above $0, cms:tier is not active as a
    # cost-allocation tag (or the tasks lack it).
    fargate_meter = next(
        (ln["usd"] for ln in result["lines"] if ln["service"] == "fargate"), 0.0
    )
    ce_fargate = ce_result["tagged"].get("ECS/Fargate", 0.0)
    if fargate_meter > 0.0 and ce_fargate == 0.0:
        print(
            "  ERROR: CE tagged ECS/Fargate is $0.00 while meter Fargate"
            f" is ${fargate_meter:.4f}"
            " — activate cms:tier as a cost-allocation tag in Billing"
            " and confirm it shows Active; tasks may also lack the tag",
            file=sys.stderr,
        )
        return 3
    excess = ce_fargate - fargate_meter
    if excess > CE_FARGATE_TOLERANCE_ABS and excess > fargate_meter * CE_FARGATE_TOLERANCE_PCT:
        print(
            f"  ERROR: CE tagged ECS/Fargate ${ce_fargate:.4f} exceeds meter"
            f" ${fargate_meter:.4f} by ${excess:.4f}"
            f" (>{CE_FARGATE_TOLERANCE_PCT * 100:.0f}% and"
            f" >${CE_FARGATE_TOLERANCE_ABS:.2f})"
            " — live tasks may be running beyond their planned duration (see L6)",
            file=sys.stderr,
        )
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
