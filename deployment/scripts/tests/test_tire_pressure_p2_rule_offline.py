# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The P2 `maintenance.tire_pressure` rule (< 28 PSI) watches every wheel on every ingestion path.

Issue: issues/2026-12-09-flat-tire-follow-ons/ (backlog row "Flat tire follow-ons").

Before 2026-12-09 align_event_catalog_signals.py DESIRED listed tire_pressure_fl,
tire_pressure_fr and tpmsFlPress: front wheels only, and no key a D8-only FWE car sends.
seed_event_catalog.py's copy watched tire_pressure_fl only. The live row is
seed_signal_catalog.py's whole-row put (< 25, no json_fields), so it watches nothing until
align runs after it.

Pinned, for both align_event_catalog_signals.DESIRED and seed_event_catalog.EVENTS:
- each path's four wheel keys are watched, derived from the producer the same way as
  test_flat_tire_rule_offline.py (FWE from D8 + the signal catalog, simulator from its emit
  dict, OEM1 from its manifest);
- every watched key has a producer;
- the two sources list the same keys in the same order (the evaluator names the first match),
  and that list equals maintenance.flat_tire's;
- operator and threshold unchanged (< 28), and above the P0 flat threshold;
- an FWE record with only the rear-left wheel low fires on that wheel.

Reads static data only: no AWS, no network.
"""
import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))
sys.path.insert(0, str(_HERE.parent))
import test_flat_tire_rule_offline as flat  # noqa: E402
import align_event_catalog_signals  # noqa: E402
import seed_event_catalog  # noqa: E402

_EID = "maintenance.tire_pressure"


def _align_rule():
    spec = align_event_catalog_signals.DESIRED[_EID]
    return {"json_fields": spec["simple"], "threshold_operator": spec["op"],
            "threshold_value": spec["val"]}


def _seed_rule():
    rows = [e for e in seed_event_catalog.EVENTS if e["event_id"] == _EID]
    assert len(rows) == 1, rows
    return rows[0]


_SOURCES = {"align DESIRED": _align_rule, "seed_event_catalog": _seed_rule}


@pytest.mark.parametrize("source", sorted(_SOURCES))
@pytest.mark.parametrize("path,keys", [
    ("fwe", flat._fwe_wheel_keys),
    ("simulator", flat._sim_wheel_keys),
    ("oem1", flat._oem1_wheel_keys),
])
def test_every_wheel_on_every_path_is_watched(source, path, keys):
    watched = set(_SOURCES[source]()["json_fields"])
    missing = [k for k in keys() if k not in watched]
    assert not missing, f"{source}: {path} wheel keys not watched: {missing}"


@pytest.mark.parametrize("source", sorted(_SOURCES))
def test_every_watched_key_has_a_producer(source):
    produced = flat._produced_keys()
    orphans = [k for k in _SOURCES[source]()["json_fields"] if k not in produced]
    assert not orphans, f"{source}: watched keys nothing produces: {orphans}"


def test_both_sources_list_the_same_keys_in_the_same_order():
    assert list(_align_rule()["json_fields"]) == list(_seed_rule()["json_fields"])


@pytest.mark.parametrize("source", sorted(_SOURCES))
def test_p2_watches_exactly_the_flat_tire_keys(source):
    """The P2 and the P0 flat watch one key list; an extra key (e.g. tire_tread_fl, ~10 on
    every simulator car) would fire the P2 on every frame."""
    assert list(_SOURCES[source]()["json_fields"]) == list(flat._row()["json_fields"])


@pytest.mark.parametrize("source", sorted(_SOURCES))
def test_operator_and_threshold_unchanged_and_above_the_flat_threshold(source):
    rule = _SOURCES[source]()
    assert rule["threshold_operator"] == "<"
    assert float(rule["threshold_value"]) == 28.0
    assert float(rule["threshold_value"]) > float(flat._row()["threshold_value"])


@pytest.mark.parametrize("source", sorted(_SOURCES))
def test_fwe_record_with_only_the_rear_left_low_fires_on_it(source):
    record = flat._fwe_record([32.0, 32.0, 22.0, 32.0])
    fired = flat._fires(_SOURCES[source](), record)
    assert fired == flat._fwe_wheel_keys()[2], fired
