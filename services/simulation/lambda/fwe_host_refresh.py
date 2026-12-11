"""Daily FWE host refresh — replace the host, then restart the agents it was running.

Spec: .kiro/specs/2026-09-28-fwe-host-isotp-leak/ (D1).
Issue: issues/2026-08-04-can-rcvlist-orphaned-filter-leak/.

Why this exists. A running fwe-agent leaks one bound ISO-TP socket per UDS request
that no ECU answers (FWE v1.3.2 `ExampleUDSInterface::executeRequest()` returns on
sendPDU/receivePDU failure without `disconnect()`, and the destructor is
`= default`). Each socket pins an order-6 kmalloc page — about 256 KB of
unreclaimable kernel memory — so a t4g.medium reaches ENOMEM in roughly 2.5 days,
at which point DTC fetches fail with `Cannot allocate memory` and UDS fault
injection silently stops while ECS still reports the host and its tasks healthy.

Patch 4 in `Dockerfile.fwe` fixes the leak in our own image. This function is the
stopgap that keeps staging usable regardless: it bounds host age, and it also
clears an ECS agent that has lost the control plane (`agentConnected=false`), which
a code fix cannot do.

Sequence: snapshot the running agents, terminate every FWE container instance
through the Auto Scaling group without decrementing desired capacity, wait for a
replacement to register ACTIVE and connected, then restart each snapshotted agent
through the same `_agent_start` the API uses, except live-tier agents, which the
live-tier dispatcher owns and restarts itself (see `_partition`).

Credential handling. The snapshot reads `ecs:DescribeTasks` overrides, which carry
device certificates and private keys in plaintext (pre-existing exposure — see
`issues/2026-08-04-iot-private-keys-in-ecs-task-overrides/`). Only `VEHICLE_NAME`
and the `--vehicle-config` argument are extracted, and no override is ever logged
or returned.

Retries are disabled on both the function and the schedule target. A retry would
snapshot an empty cluster — the agents are not running yet — and terminate the
replacement host.
"""
from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime, timezone

import boto3

import simulation_lambda as sl

ecs = boto3.client("ecs")
autoscaling = boto3.client("autoscaling")

CLUSTER = os.environ["ECS_CLUSTER"]
ASG_NAME = os.environ.get("FWE_ASG_NAME", "")
AGENT_FAMILY_MARKER = "fwe-agent"

# Do not replace a host younger than this unless it is already unusable or the
# caller passes force. Guards against a second refresh right after a manual
# replacement, and against a retry storm.
MIN_HOST_AGE_HOURS = float(os.environ.get("FWE_MIN_HOST_AGE_HOURS", "12"))

# Replacement wait. A t4g.medium reaches ACTIVE + agentConnected in about 100 s
# (cloud-init builds can-isotp first); 10 minutes is generous without exceeding a
# 15-minute function timeout.
WAIT_TIMEOUT_S = float(os.environ.get("FWE_REFRESH_WAIT_TIMEOUT_S", "600"))
POLL_INTERVAL_S = float(os.environ.get("FWE_REFRESH_POLL_INTERVAL_S", "15"))

# Per-agent wait for the started task to become visible to list_tasks, so the next
# _agent_start's _pick_can_bus() sees it and does not reuse the interface.
VISIBILITY_TIMEOUT_S = float(os.environ.get("FWE_REFRESH_VISIBILITY_TIMEOUT_S", "60"))
VISIBILITY_POLL_INTERVAL_S = float(
    os.environ.get("FWE_REFRESH_VISIBILITY_POLL_INTERVAL_S", "3"))

# Indirected so tests can freeze time without patching the stdlib.
_sleep = time.sleep
_monotonic = time.monotonic


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _log(**fields) -> None:
    """One structured line. Never pass an ECS override through here."""
    print(json.dumps(fields, default=str))


# ── Container instances ───────────────────────────────────────────────────────

def _container_instances() -> list[dict]:
    """ACTIVE container instances in the cluster: ec2InstanceId, registeredAt, agentConnected."""
    arns: list[str] = []
    paginator_token = None
    while True:
        kwargs = {"cluster": CLUSTER, "status": "ACTIVE"}
        if paginator_token:
            kwargs["nextToken"] = paginator_token
        resp = ecs.list_container_instances(**kwargs)
        arns += resp.get("containerInstanceArns") or []
        paginator_token = resp.get("nextToken")
        if not paginator_token:
            break
    if not arns:
        return []
    out: list[dict] = []
    for i in range(0, len(arns), 100):
        detail = ecs.describe_container_instances(
            cluster=CLUSTER, containerInstances=arns[i:i + 100])
        for ci in detail.get("containerInstances") or []:
            out.append({
                "ec2InstanceId": ci.get("ec2InstanceId"),
                "agentConnected": bool(ci.get("agentConnected")),
                "registeredAt": ci.get("registeredAt"),
            })
    return out


def _asg_instance_ids() -> list[str]:
    """Instance ids in the FWE Auto Scaling group that can be terminated.

    Read from the ASG rather than from ECS so a host that never registered with
    ECS — the exact failure this refresh is meant to clear — is still replaced.

    Instances already leaving are skipped. This ASG has a drain hook, so an instance
    can sit in `Terminating:Wait`; calling terminate on it raises, and one raise
    part-way through the loop leaves earlier hosts gone with no agent restarted.
    Review cycle 1 Suggestion.
    """
    if not ASG_NAME:
        raise RuntimeError("FWE_ASG_NAME is not set; cannot identify the FWE host group")
    resp = autoscaling.describe_auto_scaling_groups(AutoScalingGroupNames=[ASG_NAME])
    groups = resp.get("AutoScalingGroups") or []
    if not groups:
        raise RuntimeError(f"Auto Scaling group {ASG_NAME} not found")
    out = []
    for i in groups[0].get("Instances") or []:
        state = i.get("LifecycleState") or ""
        if state.startswith("Terminating") or state in ("Detaching", "Detached"):
            _log(event="fwe_host_refresh.skipping_leaving_instance",
                 instanceId=i.get("InstanceId"), lifecycleState=state)
            continue
        out.append(i["InstanceId"])
    return out


def _needs_refresh(instances: list[dict]) -> tuple[bool, str]:
    """(should_refresh, reason). Age is measured on the newest host."""
    if any(not ci["agentConnected"] for ci in instances):
        return True, "a container instance has agentConnected=false"
    registered = [ci["registeredAt"] for ci in instances if ci.get("registeredAt")]
    if not registered:
        return True, "no container instance reports a registration time"
    age_h = (_utcnow() - max(registered)).total_seconds() / 3600.0
    if age_h >= MIN_HOST_AGE_HOURS:
        return True, f"newest host is {age_h:.1f}h old"
    return False, f"newest host is {age_h:.1f}h old, below the {MIN_HOST_AGE_HOURS:.0f}h floor"


# ── Snapshot ──────────────────────────────────────────────────────────────────

def _vehicle_from_overrides(overrides: dict) -> dict | None:
    """Extract {vehicleId, vin} from a task's container overrides.

    Reads only the two identity carriers. The same overrides also contain
    CERTIFICATE and PRIVATE_KEY; those are never read, returned or logged.

    Preferred source is the vehicle-ecu container's `--vehicle-config` argument,
    which carries both ids (see simulation_lambda._build_fwe_container_overrides).
    Falls back to the fwe-agent container's VEHICLE_NAME, which is the VIN,
    possibly with a legacy timestamp suffix, and resolves the vehicleId from it.
    """
    containers = (overrides or {}).get("containerOverrides") or []
    for c in containers:
        if c.get("name") != "vehicle-ecu":
            continue
        cmd = c.get("command") or []
        for i, arg in enumerate(cmd):
            if arg != "--vehicle-config" or i + 1 >= len(cmd):
                continue
            try:
                parsed = json.loads(cmd[i + 1])
            except (TypeError, ValueError):
                break
            if isinstance(parsed, list) and parsed and isinstance(parsed[0], dict):
                vid = parsed[0].get("vehicleId")
                vin = parsed[0].get("vin")
                if vid and vin:
                    return {"vehicleId": str(vid), "vin": str(vin)}
            break
    for c in containers:
        if c.get("name") != "fwe-agent":
            continue
        for env in c.get("environment") or []:
            if env.get("name") != "VEHICLE_NAME":
                continue
            raw = str(env.get("value") or "")
            if not raw:
                continue
            vin = raw.split("-")[0]  # legacy VEHICLE_NAME carried a timestamp suffix
            vid = sl._resolve_vin_to_vehicle_id(vin)
            if vid:
                return {"vehicleId": str(vid), "vin": vin}
            _log(event="snapshot.unresolved_vin", vin=vin)
    return None


def snapshot_agents() -> list[dict]:
    """[{vehicleId, vin, started_by}] for every fwe-agent task currently up, in a stable order.

    A task whose desiredStatus is STOPPED is excluded: it is already draining, and
    restarting it after the refresh would resurrect an agent an operator just stopped.

    `started_by` is `sl.START_AGENT_STARTED_BY` when the task was launched by the
    Start agent route, `sl.LIVE_TIER_STARTED_BY` when the live-tier dispatcher
    launched it, else None. It is read from the task's `startedBy`, which
    DescribeTasks already returns. The relaunch keeps the Start agent marker and
    gains nothing it didn't have (issues/2026-10-23-orphan-alarm-fires-on-start-agent/);
    the handler never relaunches a live-tier agent (see `_partition`).
    """
    arns: list[str] = []
    token = None
    while True:
        kwargs = {"cluster": CLUSTER}
        if token:
            kwargs["nextToken"] = token
        resp = ecs.list_tasks(**kwargs)
        arns += resp.get("taskArns") or []
        token = resp.get("nextToken")
        if not token:
            break
    if not arns:
        return []

    agents: list[dict] = []
    seen_vins: set[str] = set()
    for i in range(0, len(arns), 100):
        detail = ecs.describe_tasks(cluster=CLUSTER, tasks=arns[i:i + 100])
        for t in detail.get("tasks") or []:
            if AGENT_FAMILY_MARKER not in (t.get("taskDefinitionArn") or ""):
                continue
            if t.get("lastStatus") not in ("RUNNING", "PENDING", "PROVISIONING"):
                continue
            if t.get("desiredStatus") == "STOPPED":
                continue
            agent = _vehicle_from_overrides(t.get("overrides") or {})
            if not agent or agent["vin"] in seen_vins:
                continue
            seen_vins.add(agent["vin"])
            marker = t.get("startedBy")
            agent["started_by"] = (marker
                                   if marker in (sl.START_AGENT_STARTED_BY, sl.LIVE_TIER_STARTED_BY)
                                   else None)
            agents.append(agent)
    return agents


def _partition(agents: list[dict]) -> tuple[list[dict], list[dict]]:
    """(agents to relaunch, live-tier agents left to the dispatcher).

    A live-tier agent is never relaunched here. The dispatcher owns it: it starts the
    agent for a plan item's window and stops it at the window's end. The planner keeps
    every FleetWise drive clear of the refresh window (`planner._clear_of_refresh`,
    07:45-08:30Z), the dispatcher starts no agent inside it, and its heal pass
    re-ensures an in-window agent item once it ends, so an agent running at refresh
    time is either one the dispatcher will restart or one whose window is over.
    Relaunching it through `_agent_start` would also drop
    its `cms-live-tier` marker (that function accepts only None or the Start agent
    marker), leaving an agent no plan item owns, which the planner then counts as a
    non-live-tier agent and the orphan alarm reports, renewed by every later refresh
    (issues/2026-11-07-orphan-live-tier-agents-hold-cap/).
    """
    relaunch = [a for a in agents if a.get("started_by") != sl.LIVE_TIER_STARTED_BY]
    live_tier = [a for a in agents if a.get("started_by") == sl.LIVE_TIER_STARTED_BY]
    return relaunch, live_tier


# ── Wait for the replacement ──────────────────────────────────────────────────

def _wait_for_new_host(old_ids: set[str]) -> str:
    """Return the ec2InstanceId of a new ACTIVE, agentConnected container instance.

    Both conditions matter. A host that is ACTIVE but not connected cannot accept
    RunTask, and the old host stays listed for a while after termination starts,
    so an instance id already in `old_ids` is not a replacement.
    """
    deadline = _monotonic() + WAIT_TIMEOUT_S
    while True:
        for ci in _container_instances():
            iid = ci.get("ec2InstanceId")
            if iid and iid not in old_ids and ci["agentConnected"]:
                return iid
        if _monotonic() >= deadline:
            raise RuntimeError(
                f"no new connected container instance within {WAIT_TIMEOUT_S:.0f}s "
                f"(old={sorted(old_ids)})")
        _sleep(POLL_INTERVAL_S)


def _safe_error(text: object) -> str | None:
    """Bound an error string, and drop it entirely if it looks like it carries a secret.

    `_agent_start` surfaces `str(exception)` for a `run_task` failure. A botocore
    parameter-validation error echoes the offending parameter's value, and that call's
    container overrides carry CERTIFICATE and PRIVATE_KEY — so this string is a
    potential credential sink, and the summary log emits it.

    Truncation alone is not a control: a secret can sit inside the first 200
    characters as easily as after them. So this fails closed — any PEM marker or long
    base64-ish run and the message is replaced wholesale rather than trimmed. The
    exception's shape is still reported, which is what makes the failure diagnosable.

    The marker checks assume the material arrives PEM-shaped, which holds because the
    only value that can reach here comes from
    `cms-{stage}-storage-vehicle-certificates` and is a headered, 64-wrapped PEM. If
    that store ever holds a DER blob, a raw token or a JWT, add a check for it — the
    entropy heuristic below is a backstop for header-stripped base64, not a general
    secret detector.
    """
    if text is None:
        return None
    if not text:
        # Falsy-but-not-None (an empty error field) is "no error", not the string "".
        return None
    s = str(text)
    if "PRIVATE KEY" in s or "BEGIN CERTIFICATE" in s or _looks_like_key_material(s):
        # Do NOT echo any span of the original string here. An earlier version
        # reported `s.split(':')[0][:80]` as a shape hint, which for a bare PEM — no
        # colon before the body — is the key itself. A redaction that quotes its input
        # to describe it is the same mistake as a denylist written in terms of the
        # secret (see ~/.kiro/steering/public-mirror-publish.md).
        code = re.search(r"\(([A-Za-z]{1,40}(?:Exception|Error|Fault))\)", s)
        detail = f" awsErrorCode={code.group(1)}" if code else ""
        return f"[redacted: {len(s)} chars, credential-shaped material]{detail}"
    return s[:200]


def _looks_like_key_material(s: str) -> bool:
    """True for a long high-entropy base64-ish run — a key body without its header.

    Deliberately narrower than "40 base64 characters in a row". An ECS task ARN ends
    `.../cms-staging-simulation/6af6a29c2eb147dc801dc03de2302ed5`, which is 43 straight
    characters of the base64 alphabet once `/` is included, so a naive run-length test
    redacts the most useful error message this function will ever see. Requiring mixed
    case and a digit inside the run excludes lowercase-hex ids and slug/path text while
    still matching real base64, which mixes all three within any 60-character window.

    Known blind spot, deliberately left in code and closed by argument instead: a
    header-stripped key body re-wrapped at 48 or 32 characters per line has no
    60-character run and would pass. It is unreachable from this path — the value that
    can reach here comes from `cms-{stage}-storage-vehicle-certificates`, which stores
    a headered, 64-wrapped PEM that the two marker checks above catch outright — and
    anything that did slip through is still bounded to 200 characters. Lowering the
    threshold far enough to cover it costs the task-ARN case, which is the more
    valuable of the two.
    """
    for run in re.findall(r"[A-Za-z0-9+/=]{60,}", s):
        if (any(c.isupper() for c in run) and any(c.islower() for c in run)
                and any(c.isdigit() for c in run)):
            return True
    return False


def _wait_for_task_visible(vin: str) -> bool:
    """Wait until the just-started agent task for `vin` is visible to list_tasks.

    Bounded and non-fatal. Returning False means the next agent may pick the same
    vcan index; that is worth recording in the summary but not worth abandoning the
    remaining restarts, which would leave more vehicles down than the race can break.
    """
    deadline = _monotonic() + VISIBILITY_TIMEOUT_S
    while True:
        if sl._check_running_tasks(vin):
            return True
        if _monotonic() >= deadline:
            _log(event="fwe_host_refresh.task_not_visible", vin_suffix=vin[-4:],
                 timeout_s=VISIBILITY_TIMEOUT_S)
            return False
        _sleep(VISIBILITY_POLL_INTERVAL_S)


# ── Restart ───────────────────────────────────────────────────────────────────

def _restart(agents: list[dict]) -> list[dict]:
    """Restart each agent via the API's own _agent_start. Attempts all, then reports.

    Restarts are serialised, and each one waits for its task to become visible to
    `ecs.list_tasks` before the next starts. That wait is load-bearing, not politeness:
    `_agent_start` picks the vcan interface with `_pick_can_bus()`, which derives
    the in-use set from `list_tasks`. `list_tasks` is eventually consistent with the
    `RunTask` that just returned, so starting two agents back to back can hand both
    `vcan0`. Two agents on one CAN bus answer each other's UDS requests, which is a
    silent wrong result rather than an error — the same failure class this spec exists
    to remove. Review cycle 1 W3.
    """
    results = []
    for a in agents:
        entry = {"vehicleId": a["vehicleId"]}
        try:
            resp = sl._agent_start({"vin": a["vin"], "vehicleId": a["vehicleId"]},
                                   started_by=a.get("started_by"))
            entry["status"] = int(resp.get("statusCode", 0))
            if entry["status"] != 200:
                body = resp.get("body")
                try:
                    err = (json.loads(body) or {}).get("error")
                except (TypeError, ValueError):
                    err = "unparseable response body"
                entry["error"] = _safe_error(err)
        except Exception as exc:  # noqa: BLE001 — attempt every agent, report after
            entry["status"] = 0
            entry["error"] = f"{type(exc).__name__}: {_safe_error(exc)}"
        if entry["status"] == 200:
            entry["visible"] = _wait_for_task_visible(a["vin"])
        results.append(entry)
    return results


# ── Handler ───────────────────────────────────────────────────────────────────

def handler(event, context):  # noqa: ANN001
    """Refresh the FWE host and restart the agents it was running, except live-tier ones.

    event: {"dryRun": bool, "force": bool}. `dryRun` reports what would happen and
    changes nothing. `force` skips the host-age floor.

    Raises on a failed replacement or any failed restart, so the
    cms-<stage>-fwe-host-refresh-failed alarm fires. A refresh that terminates the
    host and then fails to restart agents is the outcome this stopgap exists to
    prevent, so it must not be silent.
    """
    event = event or {}
    dry_run = bool(event.get("dryRun"))
    force = bool(event.get("force"))

    asg_ids = _asg_instance_ids()
    if not asg_ids:
        raise RuntimeError(f"Auto Scaling group {ASG_NAME} has no instances to refresh")

    instances = _container_instances()
    should, reason = (True, "force") if force else _needs_refresh(instances)
    unregistered = sorted(set(asg_ids) - {ci["ec2InstanceId"] for ci in instances})
    if unregistered and not should:
        should, reason = True, f"instances not registered with ECS: {unregistered}"

    agents, live_tier_agents = _partition(snapshot_agents())
    base = {
        "event": "fwe_host_refresh",
        "cluster": CLUSTER,
        "asg": ASG_NAME,
        "instances": sorted(asg_ids),
        "agents": [{"vehicleId": a["vehicleId"]} for a in agents],
        # Running at refresh time but left to the live-tier dispatcher (see _partition).
        "liveTierNotRelaunched": [{"vehicleId": a["vehicleId"]} for a in live_tier_agents],
        "reason": reason,
    }

    if not should:
        out = {**base, "result": "skipped"}
        _log(**out)
        return out

    if dry_run:
        out = {**base, "result": "dry-run"}
        _log(**out)
        return out

    for iid in asg_ids:
        autoscaling.terminate_instance_in_auto_scaling_group(
            InstanceId=iid,
            # Never decrement: the group must launch a replacement.
            ShouldDecrementDesiredCapacity=False,
        )
        _log(event="fwe_host_refresh.terminated", instanceId=iid)

    new_id = _wait_for_new_host(set(asg_ids))
    _log(event="fwe_host_refresh.replacement_ready", instanceId=new_id)

    results = _restart(agents)
    failed = [r for r in results if r.get("status") != 200]
    out = {**base, "result": "refreshed", "newInstance": new_id, "agents": results}
    _log(**out)
    if failed:
        raise RuntimeError(
            f"{len(failed)} of {len(results)} agents failed to restart after the host "
            f"refresh: {[f['vehicleId'] for f in failed]}")
    return out
