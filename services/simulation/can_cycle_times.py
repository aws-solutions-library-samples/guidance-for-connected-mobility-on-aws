# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""CAN cycle-time helpers for the cyclic bus scheduler (spec § D2 / T2.1).

EVENT_MESSAGES  frozenset of frame IDs that have no cycle time (sent once per
                tick rather than on a periodic schedule). Empty in A1; stage 4
                does not add frame 458 (the DBC assigned it GenMsgCycleTime 1000,
                like frame 457), so this set stays empty through the merge.

cycle_times(db) dict mapping frame_id -> cycle time in ms for every non-event
                message. Raises ValueError naming any message that has neither a
                cycle_time nor an entry in EVENT_MESSAGES.
"""
from __future__ import annotations

import cantools

# Frame IDs for messages that are event-driven (no cycle time).
# Empty in A1. Stage 4 does not add frame 458: the DBC assigned it
# GenMsgCycleTime 1000 (like frame 457), so it is a cyclic message.
EVENT_MESSAGES: frozenset[int] = frozenset()


def cycle_times(db: cantools.db.Database) -> dict[int, int]:
    """Return {frame_id: cycle_time_ms} for every non-event message.

    Raises ValueError listing every message that has no cycle_time and is not
    in EVENT_MESSAGES, so the caller gets a single actionable error rather than
    a silent skip.
    """
    missing: list[str] = []
    result: dict[int, int] = {}
    for msg in db.messages:
        if msg.frame_id in EVENT_MESSAGES:
            continue
        if msg.cycle_time is None:
            missing.append(f"{msg.name}(id={msg.frame_id})")
        else:
            result[msg.frame_id] = int(msg.cycle_time)
    if missing:
        raise ValueError(
            "Messages have no cycle_time and are not in EVENT_MESSAGES: "
            + ", ".join(sorted(missing))
        )
    return result
