# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""campaign_schedule: parse, validate and state (spec 2026-12-23-campaign-schedule D1, D4)."""
from __future__ import annotations

import os
import sys
from decimal import Decimal

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "lambda"))

import campaign_schedule as cs  # noqa: E402

NOW = 1_800_000_000  # 2027-01-15T08:00:00Z


# ── parse_time ───────────────────────────────────────────────────────────────

@pytest.mark.parametrize("value, expected", [
    (0, 0),
    (1_800_000_000, 1_800_000_000),
    (1_800_000_000.0, 1_800_000_000),
    (Decimal("1800000000"), 1_800_000_000),
    (cs.MAX_TIME, cs.MAX_TIME),
    ("2027-01-15T08:00:00Z", 1_800_000_000),
    ("2027-01-15T08:00:00z", 1_800_000_000),
    ("2027-01-15T09:00:00+01:00", 1_800_000_000),
    ("2027-01-15T08:00:00.900Z", 1_800_000_000),
    ("  2027-01-15T08:00:00Z ", 1_800_000_000),
    (None, None),
])
def test_parse_time_accepts(value, expected):
    assert cs.parse_time("startTime", value) == expected


@pytest.mark.parametrize("value", [
    True, False, -1, 1.5, Decimal("1.5"), float("inf"), float("nan"),
    cs.MAX_TIME + 1, "", "   ", "tomorrow", "2027-01-15T08:00:00", "2027-01-15",
    "10000-01-01T00:00:00Z", [1], {"s": 1},
])
def test_parse_time_refuses(value):
    with pytest.raises(cs.ScheduleError) as exc:
        cs.parse_time("expiryTime", value)
    assert exc.value.code == cs.TIME_INVALID
    assert "expiryTime" in exc.value.message


# ── resolve (create) ─────────────────────────────────────────────────────────

def test_resolve_create_no_schedule_is_all_defaults():
    assert cs.resolve({}, None, now=NOW) == {"startTime": None, "expiryTime": None}
    assert cs.item_fields(cs.resolve({}, None, now=NOW)) == {}


def test_resolve_create_both():
    out = cs.resolve({"startTime": NOW + 120, "expiryTime": NOW + 3600}, None, now=NOW)
    assert out == {"startTime": NOW + 120, "expiryTime": NOW + 3600}
    assert cs.item_fields(out) == {"startTime": NOW + 120, "expiryTime": NOW + 3600}


def test_resolve_start_in_past_is_allowed():
    assert cs.resolve({"startTime": NOW - 86400}, None, now=NOW)["startTime"] == NOW - 86400


def test_resolve_refuses_expiry_in_past_or_now():
    for exp in (NOW, NOW - 1):
        with pytest.raises(cs.ScheduleError) as exc:
            cs.resolve({"expiryTime": exp}, None, now=NOW)
        assert exc.value.code == cs.EXPIRY_PAST


def test_resolve_accepts_expiry_one_second_ahead():
    assert cs.resolve({"expiryTime": NOW + 1}, None, now=NOW)["expiryTime"] == NOW + 1


@pytest.mark.parametrize("start, expiry", [(NOW + 100, NOW + 100), (NOW + 200, NOW + 100)])
def test_resolve_refuses_expiry_not_after_start(start, expiry):
    with pytest.raises(cs.ScheduleError) as exc:
        cs.resolve({"startTime": start, "expiryTime": expiry}, None, now=NOW)
    assert exc.value.code == cs.EXPIRY_BEFORE_START


def test_resolve_refuses_start_at_max_with_default_expiry():
    # start == the default expiry: the pair is out of order.
    with pytest.raises(cs.ScheduleError) as exc:
        cs.resolve({"startTime": cs.MAX_TIME}, None, now=NOW)
    assert exc.value.code == cs.EXPIRY_BEFORE_START


# ── resolve (update) ─────────────────────────────────────────────────────────

def test_resolve_update_absent_keys_keep_stored():
    stored = {"startTime": Decimal(NOW + 60), "expiryTime": Decimal(NOW + 600)}
    assert cs.resolve({"description": "x"}, stored, now=NOW) == {"startTime": NOW + 60, "expiryTime": NOW + 600}


def test_resolve_update_null_clears_to_default():
    stored = {"startTime": Decimal(NOW + 60), "expiryTime": Decimal(NOW + 600)}
    out = cs.resolve({"startTime": None, "expiryTime": None}, stored, now=NOW)
    assert out == {"startTime": None, "expiryTime": None}


def test_resolve_update_new_start_after_stored_expiry_refused():
    stored = {"expiryTime": Decimal(NOW + 600)}
    with pytest.raises(cs.ScheduleError) as exc:
        cs.resolve({"startTime": NOW + 900}, stored, now=NOW)
    assert exc.value.code == cs.EXPIRY_BEFORE_START


def test_resolve_update_stored_past_expiry_not_refused_as_past():
    # The past rule covers only an expiry the request sets; a description edit on an expired campaign passes.
    stored = {"expiryTime": Decimal(NOW - 600)}
    assert cs.resolve({"description": "x"}, stored, now=NOW)["expiryTime"] == NOW - 600


def test_resolve_update_body_past_expiry_refused():
    stored = {"expiryTime": Decimal(NOW + 600)}
    with pytest.raises(cs.ScheduleError) as exc:
        cs.resolve({"expiryTime": NOW - 5}, stored, now=NOW)
    assert exc.value.code == cs.EXPIRY_PAST


def test_resolve_uses_wall_clock_when_now_omitted():
    with pytest.raises(cs.ScheduleError) as exc:
        cs.resolve({"expiryTime": 1_000_000_000})  # 2001
    assert exc.value.code == cs.EXPIRY_PAST


# ── schedule_state ───────────────────────────────────────────────────────────

@pytest.mark.parametrize("row, state", [
    ({}, cs.RUNNING),
    ({"startTime": NOW + 1}, cs.SCHEDULED),
    ({"startTime": NOW}, cs.RUNNING),
    ({"startTime": NOW - 1, "expiryTime": NOW + 1}, cs.RUNNING),
    ({"expiryTime": NOW}, cs.EXPIRED),
    ({"expiryTime": NOW - 1}, cs.EXPIRED),
    ({"startTime": Decimal(NOW + 10), "expiryTime": Decimal(NOW + 20)}, cs.SCHEDULED),
    ({"startTime": "garbage"}, cs.INVALID),
    ({"expiryTime": True}, cs.INVALID),
    ({"startTime": Decimal("1.5")}, cs.INVALID),
])
def test_schedule_state(row, state):
    assert cs.schedule_state(row, now=NOW) == state


def test_with_state_copies_and_ignores_non_dicts():
    row = {"campaignId": "c", "expiryTime": NOW - 1}
    out = cs.with_state(row, now=NOW)
    assert out["scheduleState"] == cs.EXPIRED and "scheduleState" not in row
    assert cs.with_state("x", now=NOW) == "x"


def test_copy_fields_only_present_values():
    assert cs.copy_fields({"startTime": 5, "expiryTime": None, "x": 1}) == {"startTime": 5}
    assert cs.copy_fields({}) == {}


def test_max_time_is_fleetwise_default_expiry():
    # 9999-12-31T00:00:00Z, the FleetWise CreateCampaign default; the Java sync uses the same bound.
    assert cs.DEFAULT_EXPIRY == cs.MAX_TIME == 253_402_214_400
    assert cs.parse_time("expiryTime", "9999-12-31T00:00:00Z") == cs.MAX_TIME


# ── review cycle 1 S1 / S3 ───────────────────────────────────────────────────

def test_explicit_fleetwise_defaults_are_not_stored():
    """A migrated FleetWise campaign carrying startTime 0 / expiryTime 9999-12-31 keeps the unscheduled sync ID."""
    out = cs.resolve({"startTime": 0, "expiryTime": cs.DEFAULT_EXPIRY}, None, now=NOW)
    assert out == {"startTime": None, "expiryTime": None}
    assert cs.item_fields(out) == {}
    assert cs.resolve({"expiryTime": "9999-12-31T00:00:00Z"}, None, now=NOW)["expiryTime"] is None


def test_stored_string_is_invalid_and_reads_as_invalid_state():
    with pytest.raises(cs.ScheduleError):
        cs.resolve({"description": "x"}, {"startTime": "2027-01-15T08:00:00Z"}, now=NOW)
    assert cs.schedule_state({"startTime": "2099-01-01T00:00:00Z"}, now=NOW) == cs.INVALID


@pytest.mark.parametrize("row", [
    {"startTime": 2000, "expiryTime": 2000}, {"startTime": 3000, "expiryTime": 2000}, {"startTime": cs.MAX_TIME},
])
def test_stored_pair_out_of_order_is_invalid(row):
    """Review c3 S2: the Java sync refuses expiry <= start, so the state says INVALID, not SCHEDULED."""
    assert cs.schedule_state(row, now=1000) == cs.INVALID
