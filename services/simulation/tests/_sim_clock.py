# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Test clock for the simulator: patches ``realtime_telemetry_simulator.datetime`` so
``generate_telemetry_data`` stamps readings ``tick_s`` apart on a fixed car-time axis.

The simulator keeps wall-clock timestamps (production loops set ``last_timestamp`` after each
publish), so rate tests need a controlled clock rather than a simulator that invents time.
Spec 2026-12-08-critical-events-engine, review g2 W7.
"""
from __future__ import annotations

from unittest import mock


class SimClock:
    """``with SimClock(rts, tick_s=15) as clk:`` then ``clk.tick()`` before each reading."""

    def __init__(self, rts_module, tick_s: int = 15, start_ms: int = 1_796_688_000_000):
        self._rts = rts_module
        self.t_ms = start_ms - tick_s * 1000
        self.tick_ms = tick_s * 1000
        real = rts_module.datetime
        clock = self

        class _FakeDatetime(real):  # type: ignore[misc, valid-type]
            @classmethod
            def now(cls, tz=None):
                return real.fromtimestamp(clock.t_ms / 1000.0, tz)

        self._patch = mock.patch.object(rts_module, "datetime", _FakeDatetime)

    def __enter__(self) -> "SimClock":
        self._patch.start()
        return self

    def __exit__(self, *exc) -> None:
        self._patch.stop()

    def tick(self) -> None:
        self.t_ms += self.tick_ms
