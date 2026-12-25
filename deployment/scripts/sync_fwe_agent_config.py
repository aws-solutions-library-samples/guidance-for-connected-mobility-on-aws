# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Generate (or verify) the JSON copies of ``fwe_agent.yaml`` for Lambda and commands assets.

Two JSON files are kept in sync:
- ``services/data_processing/lambda/fwe_agent.json`` (campaign-validation Lambda)
- ``services/commands/fwe_agent.json`` (commands Lambda, new for stage 4)

Usage::

    python3 deployment/scripts/sync_fwe_agent_config.py          # write both JSON files
    python3 deployment/scripts/sync_fwe_agent_config.py --check  # exit 1 if either is stale
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import yaml  # PyYAML — already used by deployment/scripts/

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
_YAML_PATH = _REPO_ROOT / "deployment" / "config" / "fwe_agent.yaml"
_JSON_PATH = (
    _REPO_ROOT / "services" / "data_processing" / "lambda" / "fwe_agent.json"
)
_JSON_COMMANDS_PATH = (
    _REPO_ROOT / "services" / "commands" / "fwe_agent.json"
)

# All paths that must be in sync with the YAML.
# Note: computed inside main() to respect monkeypatching in tests.


def build_json(agent_yaml: dict) -> dict:
    """Return the dict to serialise as JSON (1:1 mapping from the YAML)."""
    return dict(agent_yaml)


_FEATURE_KEYS = (
    "custom_function_examples",
    "named_signal_interface",
    "store_and_forward",
    # Stage 4 features (spec 2026-12-02-fwe-edge-interfaces § D9)
    "obd_pids",
    "include_active_dtcs",
    "uds_dtc_fetch",
    "condition_based_fetch",
    "upload_on_request",
    "someip_collection",
    "someip_commands",
)
# Optional: absent reads as false (the refusing direction); present must be a YAML boolean.
# python_custom_functions: spec 2026-12-23-fwe-python-custom-functions D4.
_OPTIONAL_FEATURE_KEYS = ("python_custom_functions",)
_CAP_KEYS = ("max_partition_bytes", "max_car_bytes", "forward_records_per_s", "max_time_to_live_seconds")
_UINT32_MAX: int = 2 ** 32  # exclusive bound; FWE's minimumTimeToLive field is uint32 seconds

# Minimum fetch interval at which the validator warns (the validator still accepts any value;
# the agent image pins 5000 ms; a deployment setting below this may cause unexpected fan-out).
_MIN_FETCH_INTERVAL_WARN = 5000


def type_errors(agent_yaml: dict) -> list[str]:
    """Return one message per value of the wrong type; empty when the YAML is well typed.

    Feature flags must be YAML booleans; caps positive integers; fetch and upload_on_request
    settings must be valid integers.  ``upload_on_request`` feature may not be true while
    ``store_and_forward`` is false.  ``fetch.min_trigger_interval_ms`` < 5000 is a warning
    (not an error; returned by ``interval_warnings`` instead).

    ``fwe_telemetry_stack._agent_feature_properties`` refuses the same at synth.
    """
    errors = []
    features = agent_yaml.get("features")
    snf = agent_yaml.get("store_and_forward")
    if not isinstance(features, dict):
        return ["features must be a mapping"]
    if not isinstance(snf, dict):
        return ["store_and_forward must be a mapping"]
    for key in _FEATURE_KEYS:
        if not isinstance(features.get(key), bool):
            errors.append(f"features.{key} must be true or false (unquoted), got {features.get(key)!r}")
    for key in _OPTIONAL_FEATURE_KEYS:
        if key in features and not isinstance(features[key], bool):
            errors.append(f"features.{key} must be true or false (unquoted), got {features[key]!r}")
    for key in _CAP_KEYS:
        v = snf.get(key)
        if isinstance(v, bool) or not isinstance(v, int) or v <= 0:
            errors.append(f"store_and_forward.{key} must be a positive integer, got {v!r}")
        elif key == "max_time_to_live_seconds" and v >= _UINT32_MAX:
            errors.append(
                f"store_and_forward.{key} must be below 2^32 seconds (FWE uint32 field), got {v!r}"
            )

    # Stage 4: fetch settings
    fetch = agent_yaml.get("fetch")
    if fetch is not None:
        if not isinstance(fetch, dict):
            errors.append("fetch must be a mapping")
        else:
            v = fetch.get("min_trigger_interval_ms")
            if v is not None:
                if isinstance(v, bool) or not isinstance(v, int) or v <= 0:
                    errors.append(f"fetch.min_trigger_interval_ms must be a positive integer, got {v!r}")

    # Stage 4: upload_on_request settings (the section, not the feature flag)
    uor_section = agent_yaml.get("upload_on_request")
    if uor_section is not None:
        if not isinstance(uor_section, dict):
            errors.append("upload_on_request must be a mapping")
        else:
            default_hold = uor_section.get("default_hold_seconds")
            max_hold = uor_section.get("max_hold_seconds")
            if default_hold is not None:
                if isinstance(default_hold, bool) or not isinstance(default_hold, int) or default_hold < 60:
                    errors.append(
                        f"upload_on_request.default_hold_seconds must be an integer >= 60, got {default_hold!r}"
                    )
            if max_hold is not None:
                if isinstance(max_hold, bool) or not isinstance(max_hold, int) or max_hold <= 0:
                    errors.append(
                        f"upload_on_request.max_hold_seconds must be a positive integer, got {max_hold!r}"
                    )
            # default must not exceed max (only check when both are valid integers)
            if (isinstance(default_hold, int) and not isinstance(default_hold, bool) and default_hold >= 60
                    and isinstance(max_hold, int) and not isinstance(max_hold, bool) and max_hold > 0
                    and default_hold > max_hold):
                errors.append(
                    f"upload_on_request.default_hold_seconds {default_hold} > "
                    f"max_hold_seconds {max_hold}"
                )

    # Refuse upload_on_request feature=true while store_and_forward=false
    uor_feature = features.get("upload_on_request")
    snf_feature = features.get("store_and_forward")
    if uor_feature is True and snf_feature is False:
        errors.append(
            "features.upload_on_request may not be true while features.store_and_forward is false"
        )

    return errors


def interval_warnings(agent_yaml: dict) -> list[str]:
    """Return warning messages (not errors) for the agent YAML.

    Currently: warns when fetch.min_trigger_interval_ms is set and < 5000.
    These are printed to stderr but do NOT cause a non-zero exit.
    """
    warnings = []
    fetch = agent_yaml.get("fetch")
    if isinstance(fetch, dict):
        v = fetch.get("min_trigger_interval_ms")
        if isinstance(v, int) and not isinstance(v, bool) and v < _MIN_FETCH_INTERVAL_WARN:
            warnings.append(
                f"WARNING: fetch.min_trigger_interval_ms {v} is below {_MIN_FETCH_INTERVAL_WARN} ms; "
                f"condition-based fetch queries will fire at most once per {v} ms "
                f"(agent image carries {_MIN_FETCH_INTERVAL_WARN} ms as the minimum)"
            )
    return warnings


def _first_diff_key(target: dict, current: object, prefix: str = "") -> str | None:
    """Return the dotted key path of the first differing entry, or None if equal.

    Walks ``target`` recursively; ``current`` must be a dict at every level
    where ``target`` has a dict.  Missing keys in current and extra keys in
    current both count as a difference.
    """
    if not isinstance(current, dict):
        return prefix or "<root>"
    all_keys = sorted(set(target) | set(current))
    for k in all_keys:
        path = f"{prefix}.{k}" if prefix else k
        if k not in target:
            return path  # extra key in current
        if k not in current:
            return path  # missing key in current
        tv, cv = target[k], current[k]
        if isinstance(tv, dict):
            sub = _first_diff_key(tv, cv, path)
            if sub is not None:
                return sub
        elif tv != cv:
            return path
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check",
        action="store_true",
        help="Exit 1 if either JSON file is stale (don't write); exit 0 if both are up to date.",
    )
    args = parser.parse_args(argv)

    with open(_YAML_PATH) as fh:
        agent_yaml: dict = yaml.safe_load(fh)
    if not isinstance(agent_yaml, dict):
        print(f"ERROR: {_YAML_PATH} is not a YAML mapping", file=sys.stderr)
        return 2

    errors = type_errors(agent_yaml)
    if errors:
        for e in errors:
            print(f"ERROR: {_YAML_PATH}: {e}", file=sys.stderr)
        return 2

    # Emit warnings after type checks pass, but continue.
    for w in interval_warnings(agent_yaml):
        print(w, file=sys.stderr)

    target = build_json(agent_yaml)
    target_text = json.dumps(target, indent=2, ensure_ascii=False) + "\n"

    if args.check:
        stale = False
        for json_path in (_JSON_PATH, _JSON_COMMANDS_PATH):
            if not json_path.exists():
                print(
                    f"STALE: {json_path} does not exist — run without --check to generate.",
                    file=sys.stderr,
                )
                stale = True
                continue
            with open(json_path) as fh:
                current = json.load(fh)
            diff_key = _first_diff_key(target, current)
            if diff_key is not None:
                print(
                    f"STALE: {diff_key} differs in {json_path} — run without --check to regenerate.",
                    file=sys.stderr,
                )
                stale = True
        if stale:
            return 1
        print(f"OK: both JSON files are up to date.")
        return 0

    for json_path in (_JSON_PATH, _JSON_COMMANDS_PATH):
        json_path.parent.mkdir(parents=True, exist_ok=True)
        with open(json_path, "w") as fh:
            fh.write(target_text)
        print(f"Written: {json_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
