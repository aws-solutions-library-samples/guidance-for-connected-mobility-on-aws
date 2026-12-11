#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Read-only measurement of one simulated-fleet-operator run (AVX spec 2026-11-02-fi-ground-book-return D6).

Runs the checkout's own ``services/fleet_intelligence/index._handle_sim_operator_return`` against the
stage's real groundings, fleets, recall and health data, and writes nothing:

- ``readonly_guard.install_process_guard()`` runs before any boto3 client exists, so every mutating AWS call
  in this process raises ``ReadOnlyViolation``.
- The fleets table's ``get_item`` answers ``simOperatorReturnToService: True`` for a fleet row that exists.
  The setting is off on every fleet until ``set_sim_operator_fleets.py --apply``, so without this the run
  stops at the setting check. Nothing is written to the fleets table.
- The groundings table's ``update_item`` is refused in the wrapper, before botocore, and counted: each
  refused vehicle is one the run would have returned.

Prints one JSON line: the run's own counts, ``wouldReturn`` (vehicles), ``errorsByType``, ``elapsedS`` and the
Lambda's ``lambdaTimeoutS``. ``errors`` excludes would-returns (the run counts each refused write as an error;
``errorsByType["WouldReturn"]`` keeps that count). The run has no deadline here: the real run stops starting
vehicles with under 30 s of ``lambdaTimeoutS`` left, so it returns all ``wouldReturn`` cars in its first run only
if ``elapsedS`` is well under that. The handler's metrics record is captured, not printed. The Lambda's
environment is read with ``lambda:GetFunctionConfiguration`` and never printed.

Usage::

    python3 deployment/scripts/measure_sim_operator_dry_run.py --stage staging --region us-west-2
"""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import logging
import os
import sys
import time
from pathlib import Path
from typing import Any, Optional

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))
import readonly_guard  # noqa: E402

SETTING_KEY = "simOperatorReturnToService"
_WRITES = frozenset({"put_item", "update_item", "delete_item", "batch_writer"})


class WouldReturn(Exception):
    """The run reached a groundings write: this vehicle would have been returned."""


class _FleetsOn:
    """Fleets table that reads as if the setting were on, and refuses every write."""

    def __init__(self, table: Any) -> None:
        self._t = table

    def get_item(self, **kw: Any) -> dict:
        resp = self._t.get_item(**kw)
        item = resp.get("Item")
        return {**resp, "Item": {**item, SETTING_KEY: True}} if item is not None else resp

    def __getattr__(self, name: str) -> Any:
        if name in _WRITES:
            raise readonly_guard.ReadOnlyViolation(f"fleets table {name} refused")
        return getattr(self._t, name)


class _GroundingsNoWrite:
    """Groundings table whose writes are refused before botocore and counted by vehicle."""

    def __init__(self, table: Any, would: set) -> None:
        self._t, self._would = table, would

    def update_item(self, **kw: Any) -> None:
        self._would.add(kw.get("Key", {}).get("vehicleId"))
        raise WouldReturn()

    def __getattr__(self, name: str) -> Any:
        if name in _WRITES:
            raise readonly_guard.ReadOnlyViolation(f"groundings table {name} refused")
        return getattr(self._t, name)


class _ErrorTypes(logging.Handler):
    """Counts the stand-in's per-vehicle error lines by exception type (the line's last argument)."""

    def __init__(self) -> None:
        super().__init__(logging.ERROR)
        self.by_type: dict[str, int] = {}

    def emit(self, record: logging.LogRecord) -> None:
        kind = str(record.args[-1]) if isinstance(record.args, tuple) and record.args else "?"
        self.by_type[kind] = self.by_type.get(kind, 0) + 1


def _fi_function_name(lam: Any, stage: str) -> str:
    prefix = f"cms-{stage}-ui-FleetIntelligenceFunction"
    names = [f["FunctionName"] for page in lam.get_paginator("list_functions").paginate()
             for f in page["Functions"] if f["FunctionName"].startswith(prefix)]
    if len(names) != 1:
        raise SystemExit(f"expected one {prefix}* function, found {len(names)}")
    return names[0]


def measure(index: Any, table_fn: Any, groundings_table: str, fleets_table: str) -> dict:
    """Run the handler once with the wrapped tables; return its counts plus wouldReturn and error types."""
    would: set = set()

    def wrapped(name: str) -> Any:
        if name == fleets_table:
            return _FleetsOn(table_fn(name))
        if name == groundings_table:
            return _GroundingsNoWrite(table_fn(name), would)
        return table_fn(name)

    counter = _ErrorTypes()
    log = logging.getLogger("services.fleet_intelligence.sim_operator")
    log.addHandler(counter)
    real, index._table = index._table, wrapped
    started = time.monotonic()
    try:
        # The handler prints its EMF metrics record (with the Lambda's Stage value) to stdout:
        # capture it so the only output is this script's result line.
        with contextlib.redirect_stdout(io.StringIO()):
            out = index._handle_sim_operator_return(None)
    finally:
        index._table = real
        log.removeHandler(counter)
    would_errors = counter.by_type.get("WouldReturn", 0)
    return {**out, "errors": out.get("errors", 0) - would_errors, "wouldReturn": len(would - {None}),
            "errorsByType": counter.by_type, "elapsedS": round(time.monotonic() - started, 1)}


def main(argv: Optional[list[str]] = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--stage", required=True)
    parser.add_argument("--region", required=True, help="the FI Lambda's region (staging: us-west-2)")
    args = parser.parse_args(argv)

    readonly_guard.install_process_guard()  # before any client
    import boto3  # noqa: PLC0415

    lam = boto3.client("lambda", region_name=args.region)
    env = lam.get_function_configuration(FunctionName=_fi_function_name(lam, args.stage))
    os.environ.update(env.get("Environment", {}).get("Variables", {}))
    os.environ["AWS_REGION"] = os.environ["AWS_DEFAULT_REGION"] = args.region
    if not os.environ.get("SIM_OPERATOR_FLEET_IDS", "").strip():
        from set_sim_operator_fleets import DEMO_FLEET_IDS  # noqa: PLC0415
        os.environ["SIM_OPERATOR_FLEET_IDS"] = ",".join(DEMO_FLEET_IDS)  # the template's value

    sys.path.insert(0, str(_HERE.parents[1]))
    from services.fleet_intelligence import index  # noqa: PLC0415

    result = measure(index, index._table,
                     os.environ.get("GROUNDINGS_TABLE_NAME", index._GROUNDINGS_TABLE),
                     os.environ.get("FLEETS_TABLE_NAME", index._FLEETS_TABLE))
    print(json.dumps({**result, "lambdaTimeoutS": env.get("Timeout")}, sort_keys=True, default=str))


if __name__ == "__main__":
    main()
