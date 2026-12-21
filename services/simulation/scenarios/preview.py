# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Offline preview tool: write a scenario's 100 ms timeline to CSV.

Usage (from services/simulation):

    python -m scenarios.preview <name> \
        --route-length 40 \
        --powertrain ICE \
        --seed 1 \
        --csv out.csv

A synthetic "straight north" route of *route-length* points implying about
30 mph (each tick is 15 s, one point every 15 s × ~13.4 m/s = ~200 m).
The library is loaded with ``signal_ranges=CanBinding().ranges()`` for full
range validation.
"""
from __future__ import annotations

import argparse
import csv
import os
import sys

# Ensure the simulation service root is on sys.path so that
# ``from scenarios.X import ...`` and the dual-context _shared import resolve.
_HERE = os.path.dirname(os.path.abspath(__file__))
_SIM = os.path.dirname(_HERE)         # services/simulation
_SERVICES = os.path.dirname(_SIM)     # services/
_REPO = os.path.dirname(_SERVICES)    # repo root

for _p in (_SIM, _SERVICES, _REPO):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from scenarios.can_binding import CanBinding               # noqa: E402
from scenarios.motion import RoutePlan                     # noqa: E402
from scenarios.player import timeline                      # noqa: E402

try:
    from _shared.sim_scenarios import load_library         # type: ignore[import]
except ImportError:
    from services._shared.sim_scenarios import load_library  # type: ignore[import,no-redef]

# ~30 mph → 13.4 m/s.  One 15 s tick travels ~200 m northward ≈ 0.0018°.
_DELTA_LAT_PER_TICK = 0.0018   # degrees of latitude per tick at ~30 mph
_BASE_LAT = 37.4000
_BASE_LON = -122.0000


def _synthetic_route(n_points: int) -> list[dict]:
    """Return *n_points* GPS points going straight north at ~30 mph."""
    return [
        {
            "lat": _BASE_LAT + i * _DELTA_LAT_PER_TICK,
            "lng": _BASE_LON,
        }
        for i in range(n_points)
    ]


def _parse_args(argv=None):
    p = argparse.ArgumentParser(
        description="Preview a scenario as a 100 ms CSV timeline.",
    )
    p.add_argument("name", help="Scenario name (e.g. cruise, hard_braking, collision_avoidance)")
    p.add_argument("--route-length", type=int, default=40,
                   help="Number of route points (default 40, implying 585 s trip)")
    p.add_argument("--powertrain", default="ICE",
                   choices=["ICE", "HYBRID", "EV"],
                   help="Powertrain type (default ICE)")
    p.add_argument("--seed", type=int, default=1, help="RNG seed (default 1)")
    p.add_argument("--csv", metavar="OUT", default=None,
                   help="CSV output file; defaults to stdout if omitted")
    return p.parse_args(argv)


def run(argv=None):
    args = _parse_args(argv)

    binding = CanBinding()
    library = load_library(signal_ranges=binding.ranges())

    if args.name not in library:
        names = sorted(library)
        print(
            f"Unknown scenario {args.name!r}.  Available: {names}",
            file=sys.stderr,
        )
        sys.exit(1)

    doc = library[args.name]
    points = _synthetic_route(args.route_length)
    plan = RoutePlan(points=points, powertrain=args.powertrain, tick_s=15.0)

    rows = timeline(doc, plan, seed=args.seed, step_s=0.1)

    if not rows:
        print("No rows produced.", file=sys.stderr)
        sys.exit(1)

    # Collect all fieldnames across all rows (some FQNs only appear during events)
    seen = {"t"}
    for row in rows:
        seen.update(row.keys())
    fieldnames = ["t"] + sorted(f for f in seen if f != "t")

    if args.csv:
        with open(args.csv, "w", newline="", encoding="utf-8") as fh:
            writer = csv.DictWriter(fh, fieldnames=fieldnames, extrasaction="ignore",
                                    restval="")
            writer.writeheader()
            writer.writerows(rows)
        print(f"Wrote {len(rows)} rows to {args.csv}", file=sys.stderr)
    else:
        writer = csv.DictWriter(sys.stdout, fieldnames=fieldnames, extrasaction="ignore",
                                restval="")
        writer.writeheader()
        writer.writerows(rows)
        print(f"# {len(rows)} rows", file=sys.stderr)


if __name__ == "__main__":
    run()
