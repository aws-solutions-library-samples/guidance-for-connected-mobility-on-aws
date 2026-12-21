# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Generate (or verify) the JSON copy of ``fwe_collection_profiles.yaml`` for the Lambda asset.

The Lambda asset at ``services/data_processing/lambda/`` has no PyYAML, so a generated JSON
file is committed alongside the YAML and loaded at runtime by ``fwe_collection_estimate.py``.

This script augments the YAML's content by computing ``driving_hours_per_month`` per fleet
type from ``deployment/config/duty_cycle.yaml``::

    hours_per_day  = trips_per_day × miles_per_trip / avg_speed_mph
    days_per_month = (len(weekdays) or days_per_week) × 30 / 7
    hours_per_month = hours_per_day × days_per_month

Usage::

    python3 deployment/scripts/sync_fwe_collection_profiles.py          # write JSON
    python3 deployment/scripts/sync_fwe_collection_profiles.py --check  # exit 1 if stale
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import yaml  # PyYAML — already used by deployment/scripts/backfill_managed_fleet_history.py

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
_YAML_PATH = _REPO_ROOT / "deployment" / "config" / "fwe_collection_profiles.yaml"
_DUTY_PATH = _REPO_ROOT / "deployment" / "config" / "duty_cycle.yaml"
_JSON_PATH = (
    _REPO_ROOT / "services" / "data_processing" / "lambda" / "fwe_collection_profiles.json"
)

# ── Fleet types that the estimator's standard tables skip ──────────────────
_SKIP_FLEET_TYPES = {"default"}  # 'default' has no trips_per_day or avg_speed_mph


def _compute_driving_hours(duty: dict) -> dict[str, float]:
    """Return {fleet_type: hours_per_month} for each fleet type with enough fields.

    Skips fleet types listed in _SKIP_FLEET_TYPES and any missing trips_per_day /
    miles_per_trip / avg_speed_mph (they can't be used for estimates).
    """
    result: dict[str, float] = {}
    for fleet_type, props in duty.items():
        if fleet_type in _SKIP_FLEET_TYPES:
            continue
        if not all(k in props for k in ("trips_per_day", "miles_per_trip", "avg_speed_mph")):
            continue
        hours_per_day: float = (
            props["trips_per_day"] * props["miles_per_trip"] / props["avg_speed_mph"]
        )
        if "weekdays" in props:
            days_per_week: float = float(len(props["weekdays"]))
        elif "days_per_week" in props:
            days_per_week = float(props["days_per_week"])
        else:
            continue  # can't compute driving days
        days_per_month: float = days_per_week * 30.0 / 7.0
        hours_per_month: float = hours_per_day * days_per_month
        result[fleet_type] = round(hours_per_month, 2)
    return result


def build_json(profiles_yaml: dict, duty_yaml: dict) -> dict:
    """Merge the profiles YAML with computed driving hours into the output dict."""
    out = dict(profiles_yaml)  # shallow copy; nested dicts are shared (read-only here)
    out["driving_hours_per_month"] = _compute_driving_hours(duty_yaml)
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check",
        action="store_true",
        help="Exit 1 if the JSON file is stale (don't write); exit 0 if up to date.",
    )
    args = parser.parse_args(argv)

    with open(_YAML_PATH) as fh:
        profiles_yaml: dict = yaml.safe_load(fh)
    if not isinstance(profiles_yaml, dict):
        print(f"ERROR: {_YAML_PATH} is not a YAML mapping", file=sys.stderr)
        return 2

    with open(_DUTY_PATH) as fh:
        duty_yaml: dict = yaml.safe_load(fh)
    if not isinstance(duty_yaml, dict):
        print(f"ERROR: {_DUTY_PATH} is not a YAML mapping", file=sys.stderr)
        return 2

    target = build_json(profiles_yaml, duty_yaml)
    target_text = json.dumps(target, indent=2, ensure_ascii=False) + "\n"

    if args.check:
        if not _JSON_PATH.exists():
            print(
                f"STALE: {_JSON_PATH} does not exist — run without --check to generate.",
                file=sys.stderr,
            )
            return 1
        with open(_JSON_PATH) as fh:
            current_text = fh.read()
        if current_text != target_text:
            print(
                f"STALE: {_JSON_PATH} is out of date with {_YAML_PATH}. "
                f"Run without --check to regenerate.",
                file=sys.stderr,
            )
            return 1
        print(f"OK: {_JSON_PATH} is up to date.")
        return 0

    _JSON_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(_JSON_PATH, "w") as fh:
        fh.write(target_text)
    print(f"Written: {_JSON_PATH}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
