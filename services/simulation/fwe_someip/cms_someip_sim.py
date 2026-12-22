#!/usr/bin/env python3
"""SOME/IP simulator for CMS's simulated FWE cars (spec 2026-12-02-fwe-edge-interfaces, D7).

Runs inside the fwe-agent container, started by cms-fwe-launcher.sh, and offers FWE's example
SOME/IP interface (interfaces/someip/fidl/ExampleSomeipInterface.fidl) through `someipigen`, the
Python module FWE builds from the same generated code. The agent's someipCollectionInterface
subscribes to it; its someipCommandInterface calls its methods.

Values follow a fixed pattern so a live check can predict them. Each tick (1 s):

    Vehicle.ExampleSomeipInterface.X            int32   (tick % 10) * 100
    Vehicle.ExampleSomeipInterface.Temperature  int32   20 + tick % 10
    Vehicle.ExampleSomeipInterface.A1.A2.A      int32   tick % 1000
    Vehicle.ExampleSomeipInterface.A1.A2.B      bool    tick is odd
    Vehicle.ExampleSomeipInterface.A1.A2.D      double  (tick % 100) * 0.5
    Vehicle.ExampleSomeipInterface.A1.S         string  "cms-<tick % 100>"

Every other example signal keeps someipigen's initial value. The vsomeip config named by
VSOMEIP_CONFIGURATION keeps the traffic inside this container: it sets no unicast address (so local
IPC uses UNIX sockets in the container's /tmp) and turns service discovery off (so nothing is sent
to the SD multicast address). It also names this simulator ("someipigen") as the routing host,
because with service discovery off local events reach the agent only when the service's provider
is the host.
"""
from __future__ import annotations

import signal
import sys
import time

DOMAIN = "local"
INSTANCE = "commonapi.ExampleSomeipInterface"
CONNECTION = "someipigen"
PERIOD_S = 1.0

PREFIX = "Vehicle.ExampleSomeipInterface."


def values_at(tick: int) -> dict:
    """The signal values for one tick, keyed by someipigen signal name."""
    return {
        PREFIX + "X": (tick % 10) * 100,
        PREFIX + "Temperature": 20 + tick % 10,
        PREFIX + "A1.A2.A": tick % 1000,
        PREFIX + "A1.A2.B": tick % 2 == 1,
        PREFIX + "A1.A2.D": (tick % 100) * 0.5,
        PREFIX + "A1.S": f"cms-{tick % 100}",
    }


def run(manager, ticks: int | None = None, sleep=time.sleep) -> int:
    """Start `manager` (a someipigen.SignalManager) and publish values. Returns the ticks done."""
    manager.start(DOMAIN, INSTANCE, CONNECTION)
    print(f"cms-someip-sim: offering {INSTANCE} on {DOMAIN} as {CONNECTION}", flush=True)
    tick = 0
    try:
        while ticks is None or tick < ticks:
            for name, value in values_at(tick).items():
                manager.set_value(name, value)
            if tick % 60 == 0:
                print(f"cms-someip-sim: tick {tick}", flush=True)
            tick += 1
            sleep(PERIOD_S)
    finally:
        manager.stop()
    return tick


def main() -> int:
    import someipigen  # built from FWE source in the agent image; on PYTHONPATH via the image's ENV

    def _term(_signum, _frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, _term)
    try:
        run(someipigen.SignalManager())
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
