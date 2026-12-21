# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""ID 112's primary catalog row names the DBC frame that carries its signal (spec 2026-12-07-vss-6-1-signal-alignment 3D.4 U7).

112 decodes ``ADASFollowingDistance`` (3D.3a). Its primary row's ``can_id`` and ``cycle_ms`` must be that frame's ID
and ``GenMsgCycleTime``, not frame 321's.
"""
from __future__ import annotations

import json
import os

import cantools

_HERE = os.path.dirname(os.path.abspath(__file__))
_SEED_JSON = os.path.join(_HERE, "..", "signal_catalog_seed.json")
_DBC = os.path.join(_HERE, "..", "..", "..", "services", "simulation", "can", "cms-fleet.dbc")


def test_112_primary_row_matches_dbc_frame_of_adas_following_distance():
    db = cantools.database.load_file(_DBC)
    (msg,) = [m for m in db.messages if any(s.name == "ADASFollowingDistance" for s in m.signals)]
    with open(_SEED_JSON) as fh:
        rows = [r for r in json.load(fh) if r["signal_id"] == "112" and "alias_of_signal_id" not in r]
    (row,) = rows
    assert int(row["can_id"], 16) == msg.frame_id == 446
    assert row["can_id"] == f"0x{msg.frame_id:X}"
    assert int(row["cycle_ms"]) == msg.cycle_time
