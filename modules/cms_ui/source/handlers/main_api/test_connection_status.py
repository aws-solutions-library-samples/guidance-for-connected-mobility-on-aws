"""Tests for main_api/connection_status.py.

The case that matters most is `test_fresh_iso_last_seen_at_is_connected`: the
pre-fix code parsed the stamp with ``int(lc) if lc.isdigit() else int(float(lc))``,
which raises on the ISO-8601 value the simulator actually writes, was swallowed
by a bare ``except``, and demoted every such vehicle to `disconnected` no matter
how fresh it was.

Run: python3 -m pytest modules/cms_ui/source/handlers/main_api/test_connection_status.py -v
"""
from __future__ import annotations

import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from connection_status import (  # noqa: E402
    CONNECTED,
    DISCONNECTED,
    STALENESS_WINDOW_S,
    parse_timestamp_ms,
    resolve_connection_status,
    resolve_last_seen_ms,
)

NOW = 1_787_000_000_000  # fixed epoch ms so every case is deterministic


def _iso(offset_s: float) -> str:
    dt = datetime.fromtimestamp(NOW / 1000, tz=timezone.utc) + timedelta(seconds=offset_s)
    return dt.isoformat()


# --- the live defect -------------------------------------------------------

def test_fresh_iso_last_seen_at_is_connected():
    """THE regression. Pre-fix this returned disconnected for a healthy vehicle."""
    meta = {"connectionStatus": "connected", "lastSeenAt": _iso(-30)}
    assert resolve_connection_status(meta, now_ms=NOW) == CONNECTED


def test_stale_iso_last_seen_at_is_disconnected():
    meta = {"connectionStatus": "connected", "lastSeenAt": _iso(-(STALENESS_WINDOW_S + 60))}
    assert resolve_connection_status(meta, now_ms=NOW) == DISCONNECTED


def test_iso_with_trailing_z_is_parsed():
    meta = {"connectionStatus": "connected", "lastSeenAt": "2026-08-19T19:34:42Z"}
    assert parse_timestamp_ms(meta["lastSeenAt"]) is not None


# --- other accepted stamp shapes -----------------------------------------

def test_epoch_ms_int_is_connected():
    meta = {"connectionStatus": "connected", "lastConnectedAt": NOW - 5_000}
    assert resolve_connection_status(meta, now_ms=NOW) == CONNECTED


def test_epoch_ms_numeric_string_is_connected():
    meta = {"connectionStatus": "connected", "lastConnectedAt": str(NOW - 5_000)}
    assert resolve_connection_status(meta, now_ms=NOW) == CONNECTED


def test_boundary_just_inside_window_is_connected():
    meta = {"connectionStatus": "connected", "lastSeenAt": _iso(-(STALENESS_WINDOW_S - 1))}
    assert resolve_connection_status(meta, now_ms=NOW) == CONNECTED


# --- fail-closed behaviour -----------------------------------------------

def test_absent_status_is_disconnected():
    """Was `meta.get("connectionStatus", "connected")` — a fail-open default."""
    assert resolve_connection_status({"lastSeenAt": _iso(-1)}, now_ms=NOW) == DISCONNECTED


def test_unparseable_stamp_is_disconnected():
    meta = {"connectionStatus": "connected", "lastSeenAt": "not-a-timestamp"}
    assert resolve_connection_status(meta, now_ms=NOW) == DISCONNECTED


def test_missing_stamp_is_disconnected():
    assert resolve_connection_status({"connectionStatus": "connected"}, now_ms=NOW) == DISCONNECTED


def test_empty_stamp_is_disconnected():
    meta = {"connectionStatus": "connected", "lastSeenAt": "   "}
    assert resolve_connection_status(meta, now_ms=NOW) == DISCONNECTED


def test_bool_stamp_is_rejected():
    """bool is an int subclass; True must not read as epoch 1."""
    assert parse_timestamp_ms(True) is None


# --- never promotes -------------------------------------------------------

def test_stored_disconnected_is_never_promoted():
    meta = {"connectionStatus": "disconnected", "lastSeenAt": _iso(0)}
    assert resolve_connection_status(meta, now_ms=NOW) == DISCONNECTED


def test_uppercase_connected_is_honoured():
    meta = {"connectionStatus": "CONNECTED", "lastSeenAt": _iso(-10)}
    assert resolve_connection_status(meta, now_ms=NOW) == CONNECTED


# --- field precedence ----------------------------------------------------

def test_last_connected_at_wins_over_last_seen_at():
    meta = {
        "connectionStatus": "connected",
        "lastConnectedAt": NOW - 1_000,
        "lastSeenAt": _iso(-(STALENESS_WINDOW_S + 600)),
    }
    assert resolve_connection_status(meta, now_ms=NOW) == CONNECTED


def test_older_last_connected_at_does_not_hide_fresh_last_seen_at():
    """issues/2026-10-18-last-seen-picks-first-timestamp: an old FWE-run
    lastConnectedAt (first in field order) must not mask the simulator's fresh
    lastSeenAt heartbeat. First-readable-wins returned disconnected here."""
    meta = {
        "connectionStatus": "connected",
        "lastConnectedAt": NOW - 20 * 3600 * 1000,
        "lastSeenAt": _iso(-30),
    }
    assert resolve_connection_status(meta, now_ms=NOW) == CONNECTED


def test_last_seen_ms_is_the_newest_of_all_fields():
    """The newest parseable stamp wins whatever field holds it, including the
    last one; older fields come first in field order here on purpose."""
    meta = {
        "lastConnectedAt": NOW - 3_600_000,
        "lastSeenAt": _iso(-600),
        "lastConnected": _iso(-5),
    }
    assert resolve_last_seen_ms(meta) == NOW - 5_000
    assert resolve_last_seen_ms({**meta, "lastConnected": _iso(-7200)}) == NOW - 600_000


def test_falls_through_to_last_connected():
    meta = {"connectionStatus": "connected", "lastConnected": _iso(-5)}
    assert resolve_connection_status(meta, now_ms=NOW) == CONNECTED


def test_unparseable_first_field_falls_through_to_next():
    """An unparseable lastConnectedAt must not mask a good lastSeenAt."""
    meta = {
        "connectionStatus": "connected",
        "lastConnectedAt": "garbage",
        "lastSeenAt": _iso(-10),
    }
    assert resolve_connection_status(meta, now_ms=NOW) == CONNECTED


def test_window_is_three_heartbeats():
    """Guards the coupling this module documents."""
    assert STALENESS_WINDOW_S >= 3 * 60


def test_derivation_is_idempotent():
    """The vehicle-detail path derives on the merged record, which may already
    have been derived by _build_live_vehicle_state. Re-deriving must be a no-op,
    never a promotion."""
    meta = {"connectionStatus": "connected", "lastSeenAt": _iso(-10)}
    once = resolve_connection_status(meta, now_ms=NOW)
    twice = resolve_connection_status({**meta, "connectionStatus": once}, now_ms=NOW)
    assert once == twice == CONNECTED

    stale = {"connectionStatus": "connected", "lastSeenAt": _iso(-(STALENESS_WINDOW_S + 60))}
    d1 = resolve_connection_status(stale, now_ms=NOW)
    d2 = resolve_connection_status({**stale, "connectionStatus": d1}, now_ms=NOW)
    assert d1 == d2 == DISCONNECTED


# --- OEM1 / cloud-telemetry never reports connected ------------------------

def test_oem1_vehicle_never_reports_connected():
    """Product decision 2026-08-19: do not show connected for OEM1 cars.

    "connected" means a live MQTT device session. OEM1 data arrives via the cloud
    connector, so there is no session and the concept does not apply.
    """
    meta = {"connectionStatus": "connected", "lastSeenAt": _iso(-5), "oem_source": "oem1"}
    assert resolve_connection_status(meta, now_ms=NOW) == DISCONNECTED


def test_oem1_check_is_case_and_whitespace_insensitive():
    for value in ("OEM1", " oem1 ", "Oem1"):
        meta = {"connectionStatus": "connected", "lastSeenAt": _iso(-5), "oem_source": value}
        assert resolve_connection_status(meta, now_ms=NOW) == DISCONNECTED, value


def test_non_oem1_source_is_unaffected():
    meta = {"connectionStatus": "connected", "lastSeenAt": _iso(-5), "oem_source": "cms"}
    assert resolve_connection_status(meta, now_ms=NOW) == CONNECTED


def test_absent_oem_source_is_unaffected():
    """Legacy rows carry no oem_source and must keep working."""
    meta = {"connectionStatus": "connected", "lastSeenAt": _iso(-5)}
    assert resolve_connection_status(meta, now_ms=NOW) == CONNECTED


# --- iot-lifecycle rows (spec 2026-12-10-one-cloud-connection-per-car D7) ----

def test_lifecycle_row_is_not_demoted_by_staleness():
    """IoT Core sends `disconnected` on keep-alive timeout, so a lifecycle `connected` stays true."""
    meta = {
        "connectionStatus": "connected",
        "lastSeenAt": _iso(-10 * STALENESS_WINDOW_S),
        "connectionSource": "iot-lifecycle",
        "lifecycleEventMs": NOW - 10 * STALENESS_WINDOW_S * 1000,
    }
    assert resolve_connection_status(meta, now_ms=NOW) == CONNECTED


def test_lifecycle_row_taken_over_by_another_writer_is_demoted():
    """A sidecar/MQTT Direct `connected` after the lifecycle write moves lastSeenAt; 180 s applies again."""
    t0 = NOW - 600 * 1000
    meta = {
        "connectionStatus": "connected",
        "lastSeenAt": _iso(-(600 - 60)),  # a later writer, 60 s after the lifecycle event
        "connectionSource": "iot-lifecycle",
        "lifecycleEventMs": t0,
    }
    assert resolve_connection_status(meta, now_ms=NOW) == DISCONNECTED


def test_lifecycle_row_with_later_last_connected_is_demoted():
    t0 = NOW - 600 * 1000
    meta = {
        "connectionStatus": "connected",
        "lastSeenAt": _iso(-600),
        "lastConnectedAt": _iso(-500),
        "connectionSource": "iot-lifecycle",
        "lifecycleEventMs": t0,
    }
    assert resolve_connection_status(meta, now_ms=NOW) == DISCONNECTED


def test_lifecycle_source_without_event_ms_is_demoted():
    meta = {"connectionStatus": "connected", "lastSeenAt": _iso(-600), "connectionSource": "iot-lifecycle"}
    assert resolve_connection_status(meta, now_ms=NOW) == DISCONNECTED


def test_lifecycle_disconnected_row_stays_disconnected():
    meta = {"connectionStatus": "disconnected", "lastSeenAt": _iso(-5), "connectionSource": "iot-lifecycle"}
    assert resolve_connection_status(meta, now_ms=NOW) == DISCONNECTED


def test_lifecycle_oem1_row_still_never_connected():
    meta = {
        "connectionStatus": "connected",
        "lastSeenAt": _iso(-5),
        "connectionSource": "iot-lifecycle",
        "oem_source": "oem1",
    }
    assert resolve_connection_status(meta, now_ms=NOW) == DISCONNECTED


def test_other_source_rows_keep_staleness_demotion():
    """Rows written the old way (no or another connectionSource) still age out."""
    stale = _iso(-(STALENESS_WINDOW_S + 1))
    results = {
        source: resolve_connection_status(
            {"connectionStatus": "connected", "lastSeenAt": stale, **({"connectionSource": source} if source else {})},
            now_ms=NOW,
        )
        for source in (None, "presence-loop", "IOT-LIFECYCLE")
    }
    assert results == {None: DISCONNECTED, "presence-loop": DISCONNECTED, "IOT-LIFECYCLE": DISCONNECTED}


def test_lifecycle_last_seen_round_trips_to_event_ms():
    """The processor writes lastSeenAt as this ISO form of the event ms; the last-writer check needs it exact."""
    for ts in range(NOW - 5000, NOW + 5000, 7):
        seen = datetime.fromtimestamp(ts / 1000, tz=timezone.utc).isoformat()
        meta = {"connectionStatus": "connected", "lastSeenAt": seen,
                "connectionSource": "iot-lifecycle", "lifecycleEventMs": ts}
        assert resolve_connection_status(meta, now_ms=NOW + 10 * STALENESS_WINDOW_S * 1000) == CONNECTED, ts


# --- far-future stamps (security review S1 of 2026-10-18, prompt 160) ------------------
# Mutants caught: drop the skew check in resolve_last_seen_ms (first two tests), drop it on
# message_ts (third), skew 0 (fourth: a stamp a minute ahead of the reader's clock is normal).


def test_far_future_last_seen_does_not_keep_a_car_connected():
    meta = {"connectionStatus": "connected", "lastSeenAt": _iso(30 * 24 * 3600)}
    assert resolve_connection_status(meta, NOW) == DISCONNECTED


def test_far_future_field_does_not_hide_the_real_stale_one():
    meta = {"connectionStatus": "connected",
            "lastSeenAt": _iso(-3600), "lastConnectedAt": NOW + 10 * 24 * 3600 * 1000}
    assert resolve_last_seen_ms(meta, NOW) == parse_timestamp_ms(_iso(-3600))
    assert resolve_connection_status(meta, NOW) == DISCONNECTED


def test_far_future_message_ts_is_ignored():
    meta = {"connectionStatus": "connected", "lastSeenAt": _iso(-3600)}
    assert resolve_connection_status(meta, NOW, message_ts=_iso(7 * 24 * 3600)) == DISCONNECTED


def test_small_clock_skew_still_counts_as_fresh():
    meta = {"connectionStatus": "connected", "lastSeenAt": _iso(60)}
    assert resolve_connection_status(meta, NOW) == CONNECTED


def test_future_skew_threshold_is_300_seconds_at_the_boundary():
    """Review cycle 1 W1: pin the threshold, not just 'days ahead is ignored'.

    Mutants caught: FUTURE_SKEW_S widened (6 days passed every test above) or narrowed.
    """
    from connection_status import FUTURE_SKEW_S
    assert FUTURE_SKEW_S == 300
    inside = {"connectionStatus": "connected", "lastSeenAt": NOW + (FUTURE_SKEW_S - 1) * 1000}
    outside = {"connectionStatus": "connected", "lastSeenAt": NOW + (FUTURE_SKEW_S + 1) * 1000}
    assert resolve_connection_status(inside, NOW) == CONNECTED
    assert resolve_connection_status(outside, NOW) == DISCONNECTED
    stale = {"connectionStatus": "connected", "lastSeenAt": _iso(-3600)}
    assert resolve_connection_status(stale, NOW, message_ts=NOW + (FUTURE_SKEW_S - 1) * 1000) == CONNECTED
    assert resolve_connection_status(stale, NOW, message_ts=NOW + (FUTURE_SKEW_S + 1) * 1000) == DISCONNECTED
