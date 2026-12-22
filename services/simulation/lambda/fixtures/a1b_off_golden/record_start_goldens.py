#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Recorder for start-path golden call logs (spec 2026-12-07-fwe-realistic-bus-switch T1.2).

CLI::

    python record_start_goldens.py \\
        --tree <repo root> --out <dir> \\
        [--case NAME]... \\
        [--settings-item FILE | --settings-error]

Importable API::

    from record_start_goldens import record, strip_settings_calls, CASES

    goldens = record(tree="/path/to/main-tree")
    # goldens: dict[case_name, list[call_record]]

Each call record has the shape::

    {"service": str, "resource": str|None, "op": str, "kwargs": dict,
     "settings"?: True}

``strip_settings_calls(calls)`` removes entries where ``settings=True``,
useful for off-pin comparisons that ignore the T3.1 settings read.

The child runner is ``_a1b_child.py`` in the same directory.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

# ---------------------------------------------------------------------------
# Case definitions
# ---------------------------------------------------------------------------
_VEHICLE_ID = "MRDN0000000000014"
_VIN = "VINTEST0001"
_RUNNING_AGENT = "arn:aws:ecs:us-west-2:111:task/cl/agent-running"

CASES = [
    "fresh_sidecar",
    "warm_agent",
    "live_tier",
    "multi_car_trip_task",
    "mqtt_direct",
    "fresh_sidecar_off",
    "warm_agent_off",
]

_CASE_CONFIGS: dict = {
    "fresh_sidecar": {
        "config": {
            "mode": "fwe",
            "trips": 1,
            "vehicles": [{"vehicleId": _VEHICLE_ID, "vin": _VIN}],
        },
        "running_agent": None,
        "live_tier": None,
    },
    "warm_agent": {
        "config": {
            "mode": "fwe",
            "trips": 1,
            "vehicles": [{"vehicleId": _VEHICLE_ID, "vin": _VIN}],
        },
        "running_agent": _RUNNING_AGENT,
        "live_tier": None,
    },
    "live_tier": {
        "config": {
            "mode": "fwe",
            "trips": 1,
            "vehicles": [{"vehicleId": _VEHICLE_ID, "vin": _VIN}],
        },
        "running_agent": _RUNNING_AGENT,
        "live_tier": {"plan_item": "2026-01-01#drive#001", "extra_args": []},
    },
    "multi_car_trip_task": {
        "config": {
            "mode": "fwe",
            "trips": 1,
            "vehicles": [
                {"vehicleId": _VEHICLE_ID, "vin": _VIN},
                {"vehicleId": "MRDN0000000000015", "vin": "VINTEST0002"},
            ],
        },
        "running_agent": None,
        "live_tier": None,
    },
    "mqtt_direct": {
        "config": {
            "mode": "mqtt_direct",
            "trips": 1,
            "vehicles": [{"vehicleId": _VEHICLE_ID, "vin": _VIN}],
        },
        "running_agent": None,
        "live_tier": None,
    },
    "fresh_sidecar_off": {
        "config": {
            "mode": "fwe",
            "trips": 1,
            "vehicles": [{"vehicleId": _VEHICLE_ID, "vin": _VIN}],
            "realistic_bus": "off",
        },
        "running_agent": None,
        "live_tier": None,
    },
    "warm_agent_off": {
        "config": {
            "mode": "fwe",
            "trips": 1,
            "vehicles": [{"vehicleId": _VEHICLE_ID, "vin": _VIN}],
            "realistic_bus": "off",
        },
        "running_agent": _RUNNING_AGENT,
        "live_tier": None,
    },
}

_HERE = Path(__file__).parent
_CHILD_SCRIPT = _HERE / "_a1b_child.py"


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def strip_settings_calls(calls: list[dict]) -> list[dict]:
    """Return calls with settings-table entries removed (for off-pin comparisons)."""
    return [c for c in calls if not c.get("settings")]


def record(
    tree: "str | Path",
    cases: "list[str] | None" = None,
    settings_item: "dict | None" = None,
    settings_error: bool = False,
    settings_env: bool = False,
) -> dict[str, list[dict]]:
    """Record golden call logs for each case from the given source tree.

    Args:
        tree: Absolute path to the git-archive root (repo root).
        cases: Which case names to record; None records all CASES.
        settings_item: If set, the DynamoDB Item the settings table returns.
        settings_error: If True, the settings table raises a ClientError.
        settings_env: If True, SIM_SETTINGS_TABLE is set even with no item
            (table returns empty; use for the "no item" settings state).

    Returns:
        dict mapping case name to ordered list of boto3 call records.
    """
    tree = Path(tree)
    to_run = cases if cases is not None else CASES
    result = {}
    for case in to_run:
        result[case] = _run_case(tree, case, settings_item, settings_error, settings_env)
    return result


# ---------------------------------------------------------------------------
# Subprocess runner
# ---------------------------------------------------------------------------

def _run_case(
    tree: Path,
    case: str,
    settings_item: "dict | None",
    settings_error: bool,
    settings_env: bool = False,
) -> list[dict]:
    """Run one case in a fresh subprocess; return the call list."""
    child_input = json.dumps({
        "tree": str(tree),
        "case": case,
        "case_config": _CASE_CONFIGS[case],
        "settings_item": settings_item,
        "settings_error": settings_error,
        "settings_env": settings_env,
    })

    env = os.environ.copy()
    env["PYTHONHASHSEED"] = "0"
    for var in ("AWS_PROFILE", "AWS_DEFAULT_PROFILE"):
        env.pop(var, None)
    env["AWS_MAX_ATTEMPTS"] = "1"
    env["AWS_CONFIG_FILE"] = "/dev/null"
    env["AWS_SHARED_CREDENTIALS_FILE"] = "/dev/null"
    env.pop("SIM_SETTINGS_TABLE", None)

    result = subprocess.run(
        [sys.executable, str(_CHILD_SCRIPT)],
        input=child_input,
        capture_output=True,
        text=True,
        env=env,
    )

    if result.returncode != 0:
        raise RuntimeError(
            "Child failed for case %r (exit %d):\nSTDERR:\n%s\nSTDOUT:\n%s"
            % (case, result.returncode, result.stderr, result.stdout)
        )

    if result.stderr.strip():
        for line in result.stderr.strip().splitlines():
            print("[%s] %s" % (case, line), file=sys.stderr)

    output = json.loads(result.stdout)
    return output["calls"]


# ---------------------------------------------------------------------------
# JSON serialiser (for writing golden files)
# ---------------------------------------------------------------------------

def _default(o: object) -> object:
    if isinstance(o, Decimal):
        return str(o)
    if isinstance(o, bytes):
        return o.hex()
    if isinstance(o, (set, frozenset)):
        return sorted(str(x) for x in o)
    raise TypeError("not JSON-serializable: %r" % type(o))


def _dump(obj: object) -> str:
    return json.dumps(obj, sort_keys=True, indent=1, default=_default)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _main() -> None:  # pragma: no cover
    ap = argparse.ArgumentParser(
        description=(
            "Record start-path golden call logs from an unmodified source tree."
        )
    )
    ap.add_argument(
        "--tree", required=True,
        help="Absolute path to the repo root (git archive).",
    )
    ap.add_argument(
        "--out", required=True,
        help="Output directory for golden JSON files.",
    )
    ap.add_argument(
        "--case", dest="cases", action="append", metavar="NAME",
        help="Case name(s) to record; default: all.",
    )
    ap.add_argument(
        "--settings-item", metavar="FILE",
        help="JSON file whose content is the settings table GetItem Item.",
    )
    ap.add_argument(
        "--settings-error", action="store_true",
        help="Settings table raises ClientError instead of returning an item.",
    )
    args = ap.parse_args()

    settings_item = None
    if args.settings_item:
        with open(args.settings_item) as fh:
            settings_item = json.load(fh)

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)

    goldens = record(
        tree=args.tree,
        cases=args.cases,
        settings_item=settings_item,
        settings_error=args.settings_error,
    )

    for case_name, call_list in goldens.items():
        out_path = out_dir / ("%s.json" % case_name)
        out_path.write_text(_dump(call_list) + "\n", encoding="utf-8")
        print("Wrote %d calls -> %s" % (len(call_list), out_path))


if __name__ == "__main__":
    _main()
