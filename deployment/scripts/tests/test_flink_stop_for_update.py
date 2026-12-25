"""flink_stop_for_update.py: clean stop, READY, fresh snapshot (VSS 6.1 T3.5 step 2, 2026-12-13).

Mutants (each caught here):
  M1 Force=True in stop_application                 -> test_running_app_is_stopped_cleanly_and_snapshot_checked
  M2 snapshots-enabled check removed                 -> test_snapshots_disabled_refuses_without_stopping
  M3 fresh-snapshot check removed                    -> test_no_fresh_snapshot_fails
  M4 any status accepted                             -> test_updating_app_refuses
  M5 one snapshot page only (NextToken ignored)      -> test_fresh_snapshot_on_page_two_is_found
  M6 READY path skips the snapshot-age check         -> test_ready_app_with_old_snapshot_refuses
"""
import datetime as dt
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import flink_stop_for_update as sut  # noqa: E402

T0 = dt.datetime(2026, 12, 13, 17, 30, tzinfo=dt.timezone.utc)


def _snap(name, status="READY", secs=30):
    return {"SnapshotName": name, "SnapshotStatus": status, "SnapshotCreationTimestamp": T0 + dt.timedelta(seconds=secs)}


OLD = _snap("s-old", secs=-3 * 3600)


class FakeKda:
    def __init__(self, statuses, snapshots_enabled=True, snaps=None, stop_makes=("s-new", "READY"), page_size=50,
                 after_stop_snaps=None):
        self.statuses = list(statuses)
        self.snapshots_enabled = snapshots_enabled
        self.snaps = list(snaps or [])
        self.stop_makes = stop_makes
        self.page_size = page_size
        self.after_stop_snaps = after_stop_snaps  # list of snapshot lists returned on successive list calls
        self.stops = []

    def describe_application(self, ApplicationName):
        st = self.statuses[0] if len(self.statuses) == 1 else self.statuses.pop(0)
        return {"ApplicationDetail": {"ApplicationStatus": st, "ApplicationConfigurationDescription": {
            "ApplicationSnapshotConfigurationDescription": {"SnapshotsEnabled": self.snapshots_enabled}}}}

    def stop_application(self, ApplicationName, Force):
        self.stops.append(Force)
        if self.stop_makes:
            self.snaps.append(_snap(self.stop_makes[0], self.stop_makes[1]))

    def list_application_snapshots(self, ApplicationName, Limit, NextToken=None):
        snaps = self.snaps
        if self.after_stop_snaps:
            snaps = self.after_stop_snaps.pop(0) if len(self.after_stop_snaps) > 1 else self.after_stop_snaps[0]
        start = int(NextToken or 0)
        page = snaps[start:start + self.page_size]
        out = {"SnapshotSummaries": page}
        if start + self.page_size < len(snaps):
            out["NextToken"] = str(start + self.page_size)
        return out


def _run(kda, **kw):
    return sut.run(kda, "app", timeout_s=60, poll_s=10, sleep=lambda s: None, now=lambda: T0, **kw)


def test_running_app_is_stopped_cleanly_and_snapshot_checked(capsys):
    kda = FakeKda(["RUNNING", "STOPPING", "READY"], snaps=[OLD])
    assert _run(kda) == 0
    assert kda.stops == [False]
    assert "snapshot s-new" in capsys.readouterr().out


def test_snapshots_disabled_refuses_without_stopping():
    kda = FakeKda(["RUNNING"], snapshots_enabled=False)
    assert _run(kda) == 1
    assert kda.stops == []


def test_no_fresh_snapshot_fails():
    kda = FakeKda(["RUNNING", "READY"], snaps=[OLD], stop_makes=None)
    assert _run(kda) == 1
    assert kda.stops == [False]


def test_updating_app_refuses():
    kda = FakeKda(["UPDATING"])
    assert _run(kda) == 1
    assert kda.stops == []


def test_not_ready_in_time_fails():
    kda = FakeKda(["RUNNING"] + ["STOPPING"] * 20)
    assert _run(kda) == 1


def test_force_stopping_fails_fast():
    kda = FakeKda(["RUNNING", "STOPPING", "FORCE_STOPPING", "READY"])
    assert _run(kda) == 1


def test_running_again_after_stopping_fails_fast():
    kda = FakeKda(["RUNNING", "STOPPING", "RUNNING", "READY"])
    assert _run(kda) == 1


def test_fresh_snapshot_on_page_two_is_found():
    old = [_snap(f"s{i}", secs=-3600 - i) for i in range(60)]
    kda = FakeKda(["RUNNING", "READY"], snaps=old, page_size=50)
    assert _run(kda) == 0          # s-new is appended at index 60: page two


def test_snapshot_still_creating_is_waited_for():
    creating = [OLD, _snap("s-new", "CREATING")]
    ready = [OLD, _snap("s-new", "READY")]
    kda = FakeKda(["RUNNING", "READY"], stop_makes=None, after_stop_snaps=[creating, creating, ready])
    assert _run(kda) == 0


def test_ready_app_with_recent_snapshot_is_not_stopped(capsys):
    kda = FakeKda(["READY"], snaps=[_snap("s-recent", secs=-600)])
    assert _run(kda) == 0
    assert kda.stops == []
    assert "s-recent" in capsys.readouterr().out


def test_ready_app_with_old_snapshot_refuses():
    kda = FakeKda(["READY"], snaps=[OLD])
    assert _run(kda) == 1
    assert kda.stops == []


def test_ready_app_with_no_snapshot_refuses():
    kda = FakeKda(["READY"], snaps=[])
    assert _run(kda) == 1
