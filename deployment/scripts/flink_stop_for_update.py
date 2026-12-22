#!/usr/bin/env python3
"""Stop one Managed Flink app cleanly before a code update, so it can restart from a fresh snapshot.

Used by `make fw-processor-own-key` / `fw-processor-shared-key` before their UpdateApplication. Those recipes start
the app with RESTORE_FROM_LATEST_SNAPSHOT, which is only right when the latest snapshot holds the app's current state:
- refuses (exit 1) unless the app has snapshots enabled (a force stop takes none, and RESTORE_FROM_LATEST_SNAPSHOT
  would then restore an older snapshot);
- RUNNING: `stop-application` without Force (Managed Flink takes a snapshot), then waits for READY, failing fast on
  FORCE_STOPPING or on RUNNING again after STOPPING; then requires a READY snapshot created at or after the stop
  request (all pages read; a snapshot still CREATING is waited for, bounded);
- READY (a rerun after an earlier stop): issues no stop; requires a READY snapshot no older than
  --max-ready-snapshot-age seconds (default 1800) and prints its name and age, else refuses;
- any other status: refuses (exit 1), so it never races an update or another stop.
Exit 0 means: the app is READY and its latest READY snapshot is this stop's, or (READY path) a recent one.

VSS 6.1 T3.5 step 2 (2026-12-13): the recipes did UpdateApplication on a RUNNING app and then StartApplication,
which a running app refuses; the plan's order is clean stop, READY, update, start with restore.
"""
import argparse
import datetime as dt
import sys
import time

import boto3


def _detail(kda, app):
    return kda.describe_application(ApplicationName=app)["ApplicationDetail"]


def _snapshots_enabled(detail):
    cfg = detail.get("ApplicationConfigurationDescription", {})
    return bool(cfg.get("ApplicationSnapshotConfigurationDescription", {}).get("SnapshotsEnabled"))


def _snapshots(kda, app):
    """Every snapshot summary, following NextToken (the service doesn't document an order)."""
    out, kw = [], {"ApplicationName": app, "Limit": 50}
    while True:
        page = kda.list_application_snapshots(**kw)
        out.extend(page.get("SnapshotSummaries", []))
        token = page.get("NextToken")
        if not token:
            return out
        kw["NextToken"] = token


def _latest(snaps, status="READY"):
    ready = [s for s in snaps if s.get("SnapshotStatus") == status]
    return max(ready, key=lambda s: s["SnapshotCreationTimestamp"]) if ready else None


def run(kda, app, timeout_s=900, poll_s=10, max_ready_snapshot_age_s=1800, snapshot_wait_s=120,
        sleep=time.sleep, now=lambda: dt.datetime.now(dt.timezone.utc)):
    detail = _detail(kda, app)
    if not _snapshots_enabled(detail):
        print(f"REFUSE: {app} has snapshots disabled; a restart could not restore this stop's state")
        return 1
    st = detail["ApplicationStatus"]
    if st == "READY":
        snap = _latest(_snapshots(kda, app))
        if snap is None:
            print(f"REFUSE: {app} is READY with no READY snapshot; RESTORE_FROM_LATEST_SNAPSHOT has nothing to restore")
            return 1
        age = (now() - snap["SnapshotCreationTimestamp"]).total_seconds()
        if age > max_ready_snapshot_age_s:
            print(f"REFUSE: {app} is READY and its latest snapshot {snap['SnapshotName']} is {int(age)}s old "
                  f"(limit {max_ready_snapshot_age_s}s); check how it stopped before restoring it")
            return 1
        print(f"{app} already READY (no stop issued); latest snapshot {snap['SnapshotName']}, {int(age)}s old")
        return 0
    if st != "RUNNING":
        print(f"REFUSE: {app} is {st}; expected RUNNING or READY")
        return 1
    requested = now()
    kda.stop_application(ApplicationName=app, Force=False)
    print(f"stop-application (clean, snapshot) {app} at {requested.isoformat()}")
    waited, seen_stopping = 0, False
    while True:
        st = _detail(kda, app)["ApplicationStatus"]
        if st == "READY":
            break
        if st == "STOPPING":
            seen_stopping = True
        if st == "FORCE_STOPPING" or (st == "RUNNING" and seen_stopping):
            print(f"FAIL: {app} went to {st} after the clean stop (the snapshot likely failed)")
            return 1
        if waited >= timeout_s:
            print(f"FAIL: {app} not READY after {timeout_s}s (last status {st})")
            return 1
        sleep(poll_s)
        waited += poll_s
    cutoff = requested - dt.timedelta(seconds=5)
    waited = 0
    while True:
        snaps = _snapshots(kda, app)
        snap = _latest(snaps)
        if snap is not None and snap["SnapshotCreationTimestamp"] >= cutoff:
            break
        creating = _latest(snaps, "CREATING")
        if creating is None or creating["SnapshotCreationTimestamp"] < cutoff or waited >= snapshot_wait_s:
            print(f"FAIL: {app} READY but no READY snapshot from this stop "
                  f"(latest READY: {snap and snap['SnapshotName']}; creating: {creating and creating['SnapshotName']})")
            return 1
        sleep(poll_s)
        waited += poll_s
    print(f"{app} READY; snapshot {snap['SnapshotName']} at {snap['SnapshotCreationTimestamp']}")
    return 0


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--app", required=True)
    p.add_argument("--region", required=True)
    p.add_argument("--profile", default="")
    p.add_argument("--timeout", type=int, default=900)
    p.add_argument("--max-ready-snapshot-age", type=int, default=1800)
    a = p.parse_args(argv)
    session = boto3.Session(profile_name=a.profile or None, region_name=a.region)
    return run(session.client("kinesisanalyticsv2"), a.app, timeout_s=a.timeout,
               max_ready_snapshot_age_s=a.max_ready_snapshot_age)


if __name__ == "__main__":
    sys.exit(main())
