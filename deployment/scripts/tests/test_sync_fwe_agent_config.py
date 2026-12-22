# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for sync_fwe_agent_config.py.

Spec: 2026-12-02-fwe-campaign-expressiveness § D12.

Coverage:
  1. main() without --check writes the JSON file
  2. main() without --check is idempotent (re-run is a no-op)
  3. --check exits 0 when JSON is up to date
  4. --check exits 1 and names the key when a feature value changed  [M1]
  5. --check exits 1 when the JSON file does not exist
  6. --check exits 1 when the JSON has an extra key
  7. --check exits 1 when the JSON is missing a key
  8. build_json is a 1:1 copy of the YAML dict
"""
from __future__ import annotations

import json
import os
import sys

import pytest

# ---------------------------------------------------------------------------
# Path setup
# ---------------------------------------------------------------------------
_HERE = os.path.dirname(os.path.abspath(__file__))
_SCRIPTS_DIR = os.path.abspath(os.path.join(_HERE, ".."))
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

import sync_fwe_agent_config as _m  # noqa: E402
from sync_fwe_agent_config import build_json, main  # noqa: E402


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

_FEATURES_YAML = {
    "features": {
        "custom_function_examples": False,
        "named_signal_interface": False,
        "store_and_forward": False,
    }
}


def _write_yaml(path, data=None):
    import yaml as _yaml
    if data is None:
        data = _features_yaml_dict()
    with open(path, "w") as fh:
        _yaml.dump(data, fh, default_flow_style=False, sort_keys=False)


def _features_yaml_dict():
    return {
        "features": {
            "custom_function_examples": False,
            "named_signal_interface": False,
            "store_and_forward": False,
            # Stage 4
            "obd_pids": False,
            "include_active_dtcs": False,
            "uds_dtc_fetch": True,
            "condition_based_fetch": False,
            "upload_on_request": False,
            "someip_collection": False,
            "someip_commands": False,
        },
        "store_and_forward": {
            "max_partition_bytes": 104857600,
            "max_car_bytes": 524288000,
            "forward_records_per_s": 10,
            "max_time_to_live_seconds": 2592000,
        },
        "fetch": {
            "min_trigger_interval_ms": 5000,
        },
        "upload_on_request": {
            "default_hold_seconds": 600,
            "max_hold_seconds": 3600,
        },
    }


# ---------------------------------------------------------------------------
# 8. build_json is a 1:1 copy
# ---------------------------------------------------------------------------

def test_build_json_is_shallow_copy():
    source = _features_yaml_dict()
    result = build_json(source)
    assert result == source
    assert result is not source  # independent copy


# ---------------------------------------------------------------------------
# 1. main() writes JSON
# ---------------------------------------------------------------------------

def test_main_writes_json(tmp_path, monkeypatch):
    yaml_file = tmp_path / "fwe_agent.yaml"
    json_file = tmp_path / "fwe_agent.json"
    commands_json_file = tmp_path / "commands_fwe_agent.json"
    _write_yaml(yaml_file)
    monkeypatch.setattr(_m, "_YAML_PATH", yaml_file)
    monkeypatch.setattr(_m, "_JSON_PATH", json_file)
    monkeypatch.setattr(_m, "_JSON_COMMANDS_PATH", commands_json_file)

    rc = main([])
    assert rc == 0
    assert json_file.exists()
    data = json.loads(json_file.read_text())
    assert data == _features_yaml_dict()


# ---------------------------------------------------------------------------
# 2. main() is idempotent
# ---------------------------------------------------------------------------

def test_main_idempotent(tmp_path, monkeypatch):
    yaml_file = tmp_path / "fwe_agent.yaml"
    json_file = tmp_path / "fwe_agent.json"
    commands_json_file = tmp_path / "commands_fwe_agent.json"
    _write_yaml(yaml_file)
    monkeypatch.setattr(_m, "_YAML_PATH", yaml_file)
    monkeypatch.setattr(_m, "_JSON_PATH", json_file)
    monkeypatch.setattr(_m, "_JSON_COMMANDS_PATH", commands_json_file)

    rc1 = main([])
    text1 = json_file.read_text()
    rc2 = main([])
    text2 = json_file.read_text()
    assert rc1 == rc2 == 0
    assert text1 == text2


# ---------------------------------------------------------------------------
# 3. --check exits 0 when in sync
# ---------------------------------------------------------------------------

def test_check_passes_when_in_sync(tmp_path, monkeypatch):
    yaml_file = tmp_path / "fwe_agent.yaml"
    json_file = tmp_path / "fwe_agent.json"
    commands_json_file = tmp_path / "commands_fwe_agent.json"
    _write_yaml(yaml_file)
    monkeypatch.setattr(_m, "_YAML_PATH", yaml_file)
    monkeypatch.setattr(_m, "_JSON_PATH", json_file)
    monkeypatch.setattr(_m, "_JSON_COMMANDS_PATH", commands_json_file)

    main([])  # generate JSON
    rc = main(["--check"])
    assert rc == 0


# ---------------------------------------------------------------------------
# 4. M1: --check exits 1 and names the key when a value changed
# ---------------------------------------------------------------------------

def test_check_detects_changed_value(tmp_path, monkeypatch, capsys):
    """M1 mutant: code that ignores differences and returns 0 is caught here."""
    yaml_file = tmp_path / "fwe_agent.yaml"
    json_file = tmp_path / "fwe_agent.json"
    _write_yaml(yaml_file)
    # Write JSON matching the full features dict but with store_and_forward changed to true
    full_features = _features_yaml_dict()
    stale_data = json.loads(json.dumps(full_features))
    stale_data["features"]["store_and_forward"] = True  # changed!
    json_file.write_text(json.dumps(stale_data, indent=2) + "\n")
    monkeypatch.setattr(_m, "_YAML_PATH", yaml_file)
    monkeypatch.setattr(_m, "_JSON_PATH", json_file)
    monkeypatch.setattr(_m, "_JSON_COMMANDS_PATH", tmp_path / "commands_fwe_agent.json")
    # Also create a valid commands JSON so --check can find the diff in _JSON_PATH
    (tmp_path / "commands_fwe_agent.json").write_text(json.dumps(full_features, indent=2) + "\n")

    rc = main(["--check"])
    assert rc == 1
    # stderr should name the differing key
    captured = capsys.readouterr()
    assert "store_and_forward" in captured.err


def test_check_detects_changed_nested_key(tmp_path, monkeypatch, capsys):
    """--check names the specific nested key that differs."""
    yaml_file = tmp_path / "fwe_agent.yaml"
    json_file = tmp_path / "fwe_agent.json"
    _write_yaml(yaml_file)
    # Write JSON with custom_function_examples changed to True
    full_features = _features_yaml_dict()
    stale_data = json.loads(json.dumps(full_features))
    stale_data["features"]["custom_function_examples"] = True  # changed!
    json_file.write_text(json.dumps(stale_data, indent=2) + "\n")
    monkeypatch.setattr(_m, "_YAML_PATH", yaml_file)
    monkeypatch.setattr(_m, "_JSON_PATH", json_file)
    monkeypatch.setattr(_m, "_JSON_COMMANDS_PATH", tmp_path / "commands_fwe_agent.json")
    (tmp_path / "commands_fwe_agent.json").write_text(json.dumps(full_features, indent=2) + "\n")

    rc = main(["--check"])
    assert rc == 1
    captured = capsys.readouterr()
    assert "custom_function_examples" in captured.err


# ---------------------------------------------------------------------------
# 5. --check exits 1 when JSON does not exist
# ---------------------------------------------------------------------------

def test_check_fails_when_json_missing(tmp_path, monkeypatch):
    yaml_file = tmp_path / "fwe_agent.yaml"
    json_file = tmp_path / "fwe_agent.json"  # deliberately not created
    commands_json_file = tmp_path / "commands_fwe_agent.json"
    _write_yaml(yaml_file)
    monkeypatch.setattr(_m, "_YAML_PATH", yaml_file)
    monkeypatch.setattr(_m, "_JSON_PATH", json_file)
    monkeypatch.setattr(_m, "_JSON_COMMANDS_PATH", commands_json_file)

    rc = main(["--check"])
    assert rc == 1


# ---------------------------------------------------------------------------
# 6. --check exits 1 when JSON has an extra key
# ---------------------------------------------------------------------------

def test_check_detects_extra_key(tmp_path, monkeypatch):
    yaml_file = tmp_path / "fwe_agent.yaml"
    json_file = tmp_path / "fwe_agent.json"
    commands_json_file = tmp_path / "commands_fwe_agent.json"
    _write_yaml(yaml_file)
    full_features = _features_yaml_dict()
    extra_data = json.loads(json.dumps(full_features))
    extra_data["features"]["extra_flag"] = True  # extra key
    json_file.write_text(json.dumps(extra_data, indent=2) + "\n")
    commands_json_file.write_text(json.dumps(full_features, indent=2) + "\n")
    monkeypatch.setattr(_m, "_YAML_PATH", yaml_file)
    monkeypatch.setattr(_m, "_JSON_PATH", json_file)
    monkeypatch.setattr(_m, "_JSON_COMMANDS_PATH", commands_json_file)

    rc = main(["--check"])
    assert rc == 1


# ---------------------------------------------------------------------------
# 7. --check exits 1 when JSON is missing a key
# ---------------------------------------------------------------------------

def test_check_detects_missing_key(tmp_path, monkeypatch):
    yaml_file = tmp_path / "fwe_agent.yaml"
    json_file = tmp_path / "fwe_agent.json"
    commands_json_file = tmp_path / "commands_fwe_agent.json"
    _write_yaml(yaml_file)
    full_features = _features_yaml_dict()
    incomplete_data = json.loads(json.dumps(full_features))
    del incomplete_data["features"]["named_signal_interface"]  # missing key
    json_file.write_text(json.dumps(incomplete_data, indent=2) + "\n")
    commands_json_file.write_text(json.dumps(full_features, indent=2) + "\n")
    monkeypatch.setattr(_m, "_YAML_PATH", yaml_file)
    monkeypatch.setattr(_m, "_JSON_PATH", json_file)
    monkeypatch.setattr(_m, "_JSON_COMMANDS_PATH", commands_json_file)

    rc = main(["--check"])
    assert rc == 1


# ---------------------------------------------------------------------------
# Typed values (review g4-5 cycle 1 W3): a quoted flag refuses, in both modes
# ---------------------------------------------------------------------------

_QUOTED_YAML = """\
features:
  custom_function_examples: {cfe}
  named_signal_interface: false
  store_and_forward: {snf}
store_and_forward:
  max_partition_bytes: 104857600
  max_car_bytes: {car}
  forward_records_per_s: 10
  max_time_to_live_seconds: {ttl}
"""


@pytest.mark.parametrize("cfe,snf,car,ttl,bad_key", [
    ("false", '"false"', "524288000", "2592000", "features.store_and_forward"),
    ('"no"', "false", "524288000", "2592000", "features.custom_function_examples"),
    ("false", "false", '"524288000"', "2592000", "store_and_forward.max_car_bytes"),
    ("false", "false", "true", "2592000", "store_and_forward.max_car_bytes"),
    ("false", "false", "0", "2592000", "store_and_forward.max_car_bytes"),
    ("false", "false", "524288000", "4294967296", "store_and_forward.max_time_to_live_seconds"),
    ("false", "false", "524288000", '"2592000"', "store_and_forward.max_time_to_live_seconds"),
])
@pytest.mark.parametrize("argv", [["--check"], []])
def test_non_bool_or_non_int_value_refused(tmp_path, monkeypatch, capsys, cfe, snf, car, ttl, bad_key, argv):
    yaml_file = tmp_path / "fwe_agent.yaml"
    json_file = tmp_path / "fwe_agent.json"
    yaml_file.write_text(_QUOTED_YAML.format(cfe=cfe, snf=snf, car=car, ttl=ttl))
    monkeypatch.setattr(_m, "_YAML_PATH", yaml_file)
    monkeypatch.setattr(_m, "_JSON_PATH", json_file)
    monkeypatch.setattr(_m, "_JSON_COMMANDS_PATH", tmp_path / "commands_fwe_agent.json")
    assert main(argv) == 2
    assert bad_key in capsys.readouterr().err
    assert not json_file.exists()


def test_repo_yaml_is_well_typed():
    import yaml as _yaml
    with open(_m._YAML_PATH) as fh:
        assert _m.type_errors(_yaml.safe_load(fh)) == []


def test_repo_json_in_sync_with_yaml():
    """Review g8t cycle 1 W2: the committed fwe_agent.json matches fwe_agent.yaml.

    Flink and stage 2b read the YAML; the Lambda and the Python preflight read the JSON. Editing one without
    regenerating the other makes create/update and sync disagree. Mutant: change a YAML value without
    regenerating the JSON -> this fails.
    """
    assert main(["--check"]) == 0


# ---------------------------------------------------------------------------
# Stage 4 (spec 2026-12-02-fwe-edge-interfaces § D9): new keys and rules
# ---------------------------------------------------------------------------

def test_main_writes_both_json_copies(tmp_path, monkeypatch):
    """main() without --check writes both the lambda and the commands JSON files."""
    yaml_file = tmp_path / "fwe_agent.yaml"
    json_file = tmp_path / "lambda" / "fwe_agent.json"
    commands_json_file = tmp_path / "commands" / "fwe_agent.json"
    _write_yaml(yaml_file)
    monkeypatch.setattr(_m, "_YAML_PATH", yaml_file)
    monkeypatch.setattr(_m, "_JSON_PATH", json_file)
    monkeypatch.setattr(_m, "_JSON_COMMANDS_PATH", commands_json_file)

    rc = main([])
    assert rc == 0
    assert json_file.exists()
    assert commands_json_file.exists()
    # Both files have the same content
    assert json_file.read_text() == commands_json_file.read_text()


def test_check_catches_stale_commands_json(tmp_path, monkeypatch, capsys):
    """--check exits 1 when the commands JSON is stale (even if the lambda JSON is current).

    Mutant: services/commands/fwe_agent.json not checked by --check.
    """
    yaml_file = tmp_path / "fwe_agent.yaml"
    json_file = tmp_path / "fwe_agent.json"
    commands_json_file = tmp_path / "commands_fwe_agent.json"
    _write_yaml(yaml_file)
    monkeypatch.setattr(_m, "_YAML_PATH", yaml_file)
    monkeypatch.setattr(_m, "_JSON_PATH", json_file)
    monkeypatch.setattr(_m, "_JSON_COMMANDS_PATH", commands_json_file)

    # Generate a fresh lambda JSON (up to date)
    main([])
    assert json_file.exists()

    # Write a stale commands JSON (missing the fetch section)
    full = _features_yaml_dict()
    stale_commands = {k: v for k, v in full.items() if k != "fetch"}
    commands_json_file.write_text(json.dumps(stale_commands, indent=2) + "\n")

    rc = main(["--check"])
    assert rc == 1, "expected stale commands JSON to cause --check to fail"


def test_upload_on_request_true_while_snf_false_refused(tmp_path, monkeypatch, capsys):
    """upload_on_request feature may not be true while store_and_forward is false."""
    yaml_file = tmp_path / "fwe_agent.yaml"
    json_file = tmp_path / "fwe_agent.json"
    bad_data = _features_yaml_dict()
    bad_data["features"]["upload_on_request"] = True  # store_and_forward stays False
    import yaml as _yaml
    yaml_file.write_text(_yaml.dump(bad_data, default_flow_style=False, sort_keys=False))
    monkeypatch.setattr(_m, "_YAML_PATH", yaml_file)
    monkeypatch.setattr(_m, "_JSON_PATH", json_file)

    rc = main([])
    assert rc == 2
    err = capsys.readouterr().err
    assert "upload_on_request" in err
    assert "store_and_forward" in err


def test_min_trigger_interval_below_5000_warns_but_exits_0(tmp_path, monkeypatch, capsys):
    """fetch.min_trigger_interval_ms < 5000 is a warning (stderr, exit 0).

    Mutant: no warning printed at 4999.
    """
    yaml_file = tmp_path / "fwe_agent.yaml"
    json_file = tmp_path / "fwe_agent.json"
    commands_json_file = tmp_path / "commands_fwe_agent.json"
    warn_data = _features_yaml_dict()
    warn_data["fetch"]["min_trigger_interval_ms"] = 4999  # below 5000 → warning
    import yaml as _yaml
    yaml_file.write_text(_yaml.dump(warn_data, default_flow_style=False, sort_keys=False))
    monkeypatch.setattr(_m, "_YAML_PATH", yaml_file)
    monkeypatch.setattr(_m, "_JSON_PATH", json_file)
    monkeypatch.setattr(_m, "_JSON_COMMANDS_PATH", commands_json_file)

    rc = main([])
    assert rc == 0, "below-5000 interval must not be an error (exit 0)"
    captured = capsys.readouterr()
    assert "4999" in captured.err, "warning must name the interval"
    assert json_file.exists()


def test_min_trigger_interval_at_5000_no_warning(tmp_path, monkeypatch, capsys):
    """fetch.min_trigger_interval_ms == 5000 produces no warning."""
    yaml_file = tmp_path / "fwe_agent.yaml"
    json_file = tmp_path / "fwe_agent.json"
    commands_json_file = tmp_path / "commands_fwe_agent.json"
    _write_yaml(yaml_file)  # already has 5000
    monkeypatch.setattr(_m, "_YAML_PATH", yaml_file)
    monkeypatch.setattr(_m, "_JSON_PATH", json_file)
    monkeypatch.setattr(_m, "_JSON_COMMANDS_PATH", commands_json_file)

    rc = main([])
    assert rc == 0
    captured = capsys.readouterr()
    assert "WARNING" not in captured.err


def test_default_hold_below_60_refused(tmp_path, monkeypatch, capsys):
    """upload_on_request.default_hold_seconds must be >= 60."""
    yaml_file = tmp_path / "fwe_agent.yaml"
    json_file = tmp_path / "fwe_agent.json"
    bad_data = _features_yaml_dict()
    bad_data["upload_on_request"]["default_hold_seconds"] = 59
    import yaml as _yaml
    yaml_file.write_text(_yaml.dump(bad_data, default_flow_style=False, sort_keys=False))
    monkeypatch.setattr(_m, "_YAML_PATH", yaml_file)
    monkeypatch.setattr(_m, "_JSON_PATH", json_file)

    rc = main([])
    assert rc == 2
    assert "default_hold_seconds" in capsys.readouterr().err


def test_default_hold_above_max_refused(tmp_path, monkeypatch, capsys):
    """upload_on_request.default_hold_seconds must be <= max_hold_seconds."""
    yaml_file = tmp_path / "fwe_agent.yaml"
    json_file = tmp_path / "fwe_agent.json"
    bad_data = _features_yaml_dict()
    bad_data["upload_on_request"]["default_hold_seconds"] = 4000  # > max_hold_seconds=3600
    import yaml as _yaml
    yaml_file.write_text(_yaml.dump(bad_data, default_flow_style=False, sort_keys=False))
    monkeypatch.setattr(_m, "_YAML_PATH", yaml_file)
    monkeypatch.setattr(_m, "_JSON_PATH", json_file)

    rc = main([])
    assert rc == 2
    err = capsys.readouterr().err
    assert "default_hold_seconds" in err


_S4_QUOTED_YAML = """\
features:
  custom_function_examples: false
  named_signal_interface: false
  store_and_forward: false
  obd_pids: false
  include_active_dtcs: false
  uds_dtc_fetch: true
  condition_based_fetch: false
  upload_on_request: false
  someip_collection: false
  someip_commands: false
fetch:
  min_trigger_interval_ms: {interval}
upload_on_request:
  default_hold_seconds: 600
  max_hold_seconds: 3600
store_and_forward:
  max_partition_bytes: 104857600
  max_car_bytes: 524288000
  forward_records_per_s: 10
  max_time_to_live_seconds: 2592000
"""


@pytest.mark.parametrize("interval,bad_key", [
    ('"5000"', "fetch.min_trigger_interval_ms"),  # quoted string
    ("true", "fetch.min_trigger_interval_ms"),    # bool
    ("0", "fetch.min_trigger_interval_ms"),        # zero (not positive)
])
@pytest.mark.parametrize("argv", [["--check"], []])
def test_fetch_interval_non_int_refused(tmp_path, monkeypatch, capsys, interval, bad_key, argv):
    """fetch.min_trigger_interval_ms must be a positive integer (unquoted)."""
    yaml_file = tmp_path / "fwe_agent.yaml"
    json_file = tmp_path / "fwe_agent.json"
    yaml_file.write_text(_S4_QUOTED_YAML.format(interval=interval))
    monkeypatch.setattr(_m, "_YAML_PATH", yaml_file)
    monkeypatch.setattr(_m, "_JSON_PATH", json_file)
    monkeypatch.setattr(_m, "_JSON_COMMANDS_PATH", tmp_path / "commands_fwe_agent.json")

    assert main(argv) == 2
    assert bad_key in capsys.readouterr().err
    assert not json_file.exists()
