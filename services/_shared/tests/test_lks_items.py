# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Key builders in _shared.lks_items, and the shape of deployment/config/lks.json (spec 2026-12-01-fwe-last-known-state)."""
from __future__ import annotations

import json
import os
import sys

import pytest

_SERVICES = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if _SERVICES not in sys.path:
    sys.path.insert(0, _SERVICES)

from _shared import lks_items as li  # noqa: E402
from _shared import state_template_ids as sti  # noqa: E402

_LKS_JSON = os.path.abspath(os.path.join(_SERVICES, "..", "deployment", "config", "lks.json"))


def test_key_builders() -> None:
    assert li.template_pk("vehicle-status") == "TEMPLATE#vehicle-status"
    assert li.assign_sk("VEH-1") == "ASSIGN#VEH-1"
    assert li.status_sk("vehicle-status") == "TEMPLATE#vehicle-status"
    assert li.session_sk("vehicle-status") == "SESSION#vehicle-status"
    assert li.signal_sk(66) == "SIGNAL#66"
    for bad in (0, -1, True, "66", 1.0):
        with pytest.raises(ValueError):
            li.signal_sk(bad)


def test_item_kinds_have_distinct_sort_key_prefixes() -> None:
    """In lks-vehicle-state, SYNC / TEMPLATE# / SESSION# / SIGNAL# must never collide."""
    prefixes = [li.SYNC_SK, li.STATUS_SK_PREFIX, li.SESSION_SK_PREFIX, li.SIGNAL_SK_PREFIX]
    for a in prefixes:
        for b in prefixes:
            if a is not b:
                assert not a.startswith(b) and not b.startswith(a), (a, b)


def test_lks_json_builtins_are_valid_and_settings_present() -> None:
    with open(_LKS_JSON) as fh:
        cfg = json.load(fh)
    s = cfg["settings"]
    assert s["republishTopicPrefix"] == "cms/lks/"
    assert s["valueRetentionDays"] == 365
    assert s["watchMaxSeconds"] == 3600
    assert s["minPeriodMs"] == 1000 and s["maxPeriodMs"] == 86_400_000
    assert s["maxTemplatesPerCar"] == 20 and s["maxSignalsPerTemplate"] == 500
    names = [t["name"] for t in cfg["builtInTemplates"]]
    assert names == ["vehicle-status", "vehicle-location"]
    for t in cfg["builtInTemplates"]:
        assert sti.validate_name(t["name"]) is None
        assert sti.validate_strategy(t["defaultStrategy"]) is None
        assert sti.normalize_signal_ids(t["signalIds"]) == sorted(set(t["signalIds"]))
        assert len(t["signalIds"]) == len(set(t["signalIds"]))
    status, location = cfg["builtInTemplates"]
    assert len(status["signalIds"]) == 15
    # Location stays out of vehicle-status (spec D4): latitude 219, longitude 220, heading 36.
    assert not {219, 220, 36} & set(status["signalIds"])
    assert set(location["signalIds"]) == {219, 220, 36}
