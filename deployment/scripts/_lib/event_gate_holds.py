# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Event-catalog rows held unable to fire, shared by the seeder and the aligner (security review g3d3a cycle 1 W).

SafetyProcessor.evaluateRule returns false unless one of a rule's top-level ``json_fields`` is in the record, before it
reads ``composite_condition``. A row listed here carries NO top-level ``json_fields``: ``seed_event_catalog.py`` refuses
to write one that does, and ``align_event_catalog_signals.py`` removes the attribute. Each entry has a dated reason;
remove an entry only with the fix it names.

Kept a plain dict literal with no imports: ``SafetyProcessorCompositeSeedTest`` reads it with ``ast.literal_eval``.
"""

GATE_HELD_CLOSED: dict[str, str] = {
    # 2026-12-11 (review g3d3a cycle 1 W1): conditions[0] reads `seatbelt` "= 1", but the MQTT simulator's `seatbelt`
    # is 1 when the belt is FASTENED (seatbeltStatus = seatbelt == 1; driverSeatbelt is the inverse), so arming the
    # gate would raise seatbelt_unfastened on every belted car above 5 mph. On FWE `seatbelt` is 287's emitted field
    # (DriverSeatbeltViolation, 1 = unbelted): the same key has opposite polarity on the two paths. Held closed until
    # the field contract picks one violation-polarity field per path.
    "safety.seatbelt_unfastened": "seatbelt polarity differs MQTT vs FWE",
    # 2026-12-11 (review g3d3a fix verification S-a): with the gate armed, drowsy (> 1 m/s^2 above 60 mph) fires on
    # ~17% of healthy FWE frames at highway speed; its threshold sits inside normal cornering (decisions.md 03:20Z).
    # 2026-12-11 (3D.4 U4b): T3.10 could not restate it, for two reasons. (1) The producer's lateral model has two
    # bands only, |lateralAccel| 0-1.5 m/s^2 healthy and 5-7 harsh (realtime_telemetry_simulator.py, LATERAL
    # ACCELERATION), and no weaving model (driverDrowsy is always 0): a threshold above 1.5 fires exactly on harsh
    # cornering, which harsh_cornering already raises, so no magnitude separates weaving from cornering. (2) lateralG
    # is signed (random turn direction) and SafetyProcessor then had no |x| operator. (2) is gone: `abs>` exists since
    # U4c (SafetyProcessor.evalOp; unsafe_lane_change uses it). The hold now stands on (1) alone: no weaving signal.
    # Held closed until a weaving signal (or a pattern/duration evaluator) exists; `abs>` alone is not the fix.
    "safety.drowsy_driving": "no weaving signal: no lateral magnitude separates weaving from cornering",
    # 2026-12-11 (VSS 6.1 prompt 185, decisions.md 2026-12-11 "collision_detected"): a simple row, held the same way.
    # It carries dtc_code U3000_CRASH (AVX P0, the 911 directive) on `forward_collision_warning` /
    # `ForwardCollisionWarning`, which no tier sends: signal 111 emits `fcw_warning`, and a forward-collision WARNING
    # is not a collision (the simulator sets fcwWarning on 1 frame in 4). Any producer that later sends one of the two
    # names would raise "collision, call emergency services" on a warning. Held closed until a crash signal exists
    # (critical events stage 2, T2.5: moved there by the user 2026-12-08) and this row reads it.
    "safety.collision_detected": "no crash signal: its fields name a forward-collision warning, not a collision",
}
