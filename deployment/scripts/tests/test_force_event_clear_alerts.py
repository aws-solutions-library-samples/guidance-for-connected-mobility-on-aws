# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""force_event._clear() completes the code's open alerts after clearing dtc rows.

spec: .kiro/specs/2026-11-12-alert-completion-followons/spec.md (Decision 1, task item 4-5)

Run: cd deployment && .venv/bin/python -m pytest scripts/tests/test_force_event_clear_alerts.py -q
"""
from __future__ import annotations

import os
import sys
import time
from datetime import datetime, timezone
from unittest import mock

import boto3
import pytest
from moto import mock_aws

_HERE = os.path.dirname(os.path.abspath(__file__))
_SCRIPTS = os.path.join(_HERE, "..")
for _p in (_SCRIPTS, _HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import force_event  # noqa: E402
from _alert_tables import (  # noqa: E402
    alert_item, alert_status, create_alerts_table, create_dtc_table, put_alert,
)

_REGION = "us-west-2"
_STAGE = force_event.STAGE   # "staging" (the module-level default)
_DTC_TABLE = f"cms-{_STAGE}-storage-dtc-history"
_ALERTS_TABLE = f"cms-{_STAGE}-storage-maintenance-alerts"
_VID = "VEH-FE-1"
_EVENT = {"dtc_code": "P0217", "event_id": "maintenance.coolant_critical_overheat"}
_NOW_MS = int(time.time() * 1000)


@pytest.fixture()
def tables():
    for k, v in (("AWS_ACCESS_KEY_ID", "testing"), ("AWS_SECRET_ACCESS_KEY", "testing"),
                 ("AWS_SESSION_TOKEN", "testing"), ("AWS_DEFAULT_REGION", _REGION)):
        os.environ.setdefault(k, v)
    with mock_aws():
        ddb = boto3.resource("dynamodb", region_name=_REGION)
        yield ddb, create_dtc_table(ddb, _DTC_TABLE), create_alerts_table(ddb, _ALERTS_TABLE)


def _active_row(dtc, ts=None):
    ts = ts if ts is not None else _NOW_MS - 5000
    dtc.put_item(Item={
        "vehicleId": _VID, "timestamp": ts, "code": "P0217", "status": "ACTIVE",
    })
    return ts


# ── end-to-end: all rows cleared → alert COMPLETED ───────────────────────────

# MUTANT: drop helper call in force_event._clear → alert stays OPEN, assertion fails
def test_all_rows_cleared_alert_completed(tables):
    ddb, dtc, alerts = tables
    _active_row(dtc)
    aid = put_alert(alerts, _VID, _NOW_MS - 5000, "P0217")

    rc = force_event._clear(ddb, _VID, _EVENT)

    assert rc == 0
    assert alert_status(alerts, aid) == "COMPLETED"


# MUTANT: 'Z'-suffixed or naive instant → complete_alerts_after_clear returns "error"
#         → _clear returns 1, assertion fails
def test_offset_aware_iso_used_so_completion_succeeds(tables):
    """The now_iso passed to the helper must have a UTC offset (+00:00), not 'Z'.
    Python 3.9 datetime.fromisoformat rejects 'Z' as a suffix; the helper would
    return 'error' and _clear would return 1."""
    ddb, dtc, alerts = tables
    _active_row(dtc)
    put_alert(alerts, _VID, _NOW_MS - 5000, "P0217")

    import dtc_alert_completion as _dac
    _real = _dac.complete_alerts_after_clear
    captured = {}

    def _spy(dt, al, vid, code, now_iso):
        captured["now_iso"] = now_iso
        return _real(dt, al, vid, code, now_iso)

    with mock.patch.object(_dac, "complete_alerts_after_clear", side_effect=_spy):
        rc = force_event._clear(ddb, _VID, _EVENT)

    assert rc == 0, "helper returned an error — now_iso may be Z-suffixed or naive"
    # confirm the captured instant is offset-aware (not naive, not Z-suffixed)
    now_iso = captured["now_iso"]
    assert not now_iso.endswith("Z"), f"now_iso must not end with 'Z': {now_iso!r}"
    dt = datetime.fromisoformat(now_iso)
    assert dt.tzinfo is not None, f"now_iso must carry timezone info: {now_iso!r}"


# ── older ACTIVE row left → alert stays OPEN ─────────────────────────────────

def test_older_active_row_keeps_alert_open(tables):
    """An ACTIVE row older than the 24h query window is not cleared by _clear.
    code_rows sees it → kept → alert stays OPEN."""
    ddb, dtc, alerts = tables

    # Recent row (within 24h) → will be cleared
    recent_ts = _NOW_MS - 1000
    dtc.put_item(Item={
        "vehicleId": _VID, "timestamp": recent_ts, "code": "P0217", "status": "ACTIVE",
    })

    # Old row (more than 24h ago) → NOT in the _clear query window → stays ACTIVE
    old_ts = _NOW_MS - 25 * 3600 * 1000
    dtc.put_item(Item={
        "vehicleId": _VID, "timestamp": old_ts, "code": "P0217", "status": "ACTIVE",
    })

    aid = put_alert(alerts, _VID, _NOW_MS - 5000, "P0217")

    rc = force_event._clear(ddb, _VID, _EVENT)

    # _clear returns 0 (no helper errors) but alert stays OPEN (active row remains)
    assert rc == 0
    assert alert_status(alerts, aid) == "OPEN"


# ── nothing to clear → no helper call ────────────────────────────────────────

def test_nothing_to_clear_no_helper_call(tables):
    """No ACTIVE rows within the 24h window → nothing to clear → helper never called."""
    ddb, dtc, alerts = tables
    # No rows at all

    import dtc_alert_completion as _dac
    with mock.patch.object(_dac, "complete_alerts_after_clear") as spy:
        rc = force_event._clear(ddb, _VID, _EVENT)

    assert rc == 0
    spy.assert_not_called()


# ── helper errors propagate as return code 1 ─────────────────────────────────

# MUTANT: ignore helper errors in return → _clear returns 0, assertion fails
def test_helper_errors_return_1(tables):
    ddb, dtc, alerts = tables
    _active_row(dtc)

    import dtc_alert_completion as _dac

    with mock.patch.object(_dac, "complete_alerts_after_clear",
                           return_value={"outcome": "error", "completed": 0, "errors": 1, "activeRows": 0}):
        rc = force_event._clear(ddb, _VID, _EVENT)

    assert rc == 1


# ── uses the ddb resource it is given, not a fresh one ───────────────────────

def test_uses_given_ddb_not_ddb_resource(tables):
    """_clear must use the ``ddb`` parameter, not call ``_ddb_resource()`` again.
    If it called _ddb_resource(), the moto context would still provide a table, but
    we can verify by ensuring no call to _ddb_resource is made."""
    ddb, dtc, alerts = tables
    _active_row(dtc)
    put_alert(alerts, _VID, _NOW_MS - 5000, "P0217")

    with mock.patch.object(force_event, "_ddb_resource") as spy:
        force_event._clear(ddb, _VID, _EVENT)

    spy.assert_not_called()


# ── no_dtc_code event returns 1 without touching tables ─────────────────────

def test_event_without_dtc_code_returns_1(tables):
    ddb, dtc, alerts = tables
    rc = force_event._clear(ddb, _VID, {"event_id": "some.event"})
    assert rc == 1


def test_clear_with_dry_run_is_refused_before_any_aws_call():
    """--clear writes; with --dry-run the operator expects nothing written (review c1)."""
    argv = ["force_event.py", "--vehicle-id", _VID, "--event-id", _EVENT["event_id"],
            "--clear", "--dry-run"]
    with mock.patch.object(sys, "argv", argv), \
            mock.patch.object(force_event, "_ddb_resource") as ddb_spy, \
            mock.patch.object(force_event, "_clear") as clear_spy:
        with pytest.raises(SystemExit) as exc:
            force_event.main()
    assert exc.value.code == 2
    ddb_spy.assert_not_called()
    clear_spy.assert_not_called()


@pytest.mark.parametrize("flag, reached", [("--clear", "_clear"), ("--dry-run", "_fire")])
def test_clear_alone_and_dry_run_alone_are_not_refused(flag, reached):
    argv = ["force_event.py", "--vehicle-id", _VID, "--event-id", _EVENT["event_id"], flag]
    with mock.patch.object(sys, "argv", argv), \
            mock.patch.object(force_event, "_ddb_resource"), \
            mock.patch.object(force_event, "_load_event", return_value=dict(_EVENT)), \
            mock.patch.object(force_event, "_load_vehicle", return_value={"vehicleId": _VID}), \
            mock.patch.object(force_event, "_clear", return_value=0) as clear_spy, \
            mock.patch.object(force_event, "_fire", return_value=0) as fire_spy:
        assert force_event.main() == 0
    spy = clear_spy if reached == "_clear" else fire_spy
    other = fire_spy if reached == "_clear" else clear_spy
    spy.assert_called_once()
    other.assert_not_called()
    if reached == "_fire":
        assert fire_spy.call_args.args[-1] is True  # dry_run


# ── the cleared row leaves the active-code index (issue 2026-12-16-force-event-clear-leaves-active-code) ──

def _row(dtc, ts):
    return dtc.get_item(Key={"vehicleId": _VID, "timestamp": ts})["Item"]


# MUTANT: drop "REMOVE activeCode" from the update → activeCode stays, assertion fails
# MUTANT: drop clearedBy → assertion fails
def test_clear_removes_active_code_and_names_the_writer(tables):
    ddb, dtc, _alerts = tables
    ts = _NOW_MS - 5000
    dtc.put_item(Item={"vehicleId": _VID, "timestamp": ts, "code": "P0217", "status": "ACTIVE",
                       "activeCode": "P0217"})

    assert force_event._clear(ddb, _VID, _EVENT) == 0

    row = _row(dtc, ts)
    assert row["status"] == "CLEARED"
    assert "activeCode" not in row
    assert row["clearedBy"] == "force_event.py"
    assert row["clearedDate"].endswith("Z")


# MUTANT: drop the ConditionExpression → the concurrently cleared row is rewritten, assertion fails
# MUTANT: re-raise ConditionalCheckFailed → _clear raises, test errors
def test_row_cleared_by_another_writer_meanwhile_is_skipped_not_rewritten(tables, capsys):
    ddb, dtc, _alerts = tables
    ts = _NOW_MS - 5000
    dtc.put_item(Item={"vehicleId": _VID, "timestamp": ts, "code": "P0217", "status": "ACTIVE",
                       "activeCode": "P0217"})
    other = {"vehicleId": _VID, "timestamp": ts, "code": "P0217", "status": "CLEARED",
             "clearedDate": "2026-12-01T00:00:00Z", "clearedBy": "remote-clear"}

    class _Table:
        """The query sees the row ACTIVE; another writer clears it before the update runs."""
        cleared_meanwhile = False

        def __init__(self, real):
            self._real = real

        def query(self, **kw):
            out = self._real.query(**kw)
            if not _Table.cleared_meanwhile:  # once: the alert helper queries the same table later
                _Table.cleared_meanwhile = True
                self._real.put_item(Item=other)
            return out

        def __getattr__(self, name):
            return getattr(self._real, name)

    real_table = ddb.Table
    with mock.patch.object(ddb, "Table", side_effect=lambda n: _Table(real_table(n)) if n == _DTC_TABLE
                           else real_table(n)):
        assert force_event._clear(ddb, _VID, _EVENT) == 0

    row = _row(dtc, ts)
    assert row["clearedBy"] == "remote-clear"
    assert row["clearedDate"] == "2026-12-01T00:00:00Z"
    # MUTANT: count the skipped row as cleared → the report line changes, assertion fails
    assert "Cleared 0 P0217 row(s) for VEH-FE-1 (1 already cleared by another writer)" in capsys.readouterr().out


def test_unexpected_update_error_is_raised(tables):
    ddb, dtc, _alerts = tables
    _active_row(dtc)
    from botocore.exceptions import ClientError

    real_table = ddb.Table

    class _Boom:
        def __init__(self, real):
            self._real = real

        def update_item(self, **kw):
            raise ClientError({"Error": {"Code": "ProvisionedThroughputExceededException"}}, "UpdateItem")

        def __getattr__(self, name):
            return getattr(self._real, name)

    with mock.patch.object(ddb, "Table", side_effect=lambda n: _Boom(real_table(n)) if n == _DTC_TABLE
                           else real_table(n)):
        with pytest.raises(ClientError):
            force_event._clear(ddb, _VID, _EVENT)
