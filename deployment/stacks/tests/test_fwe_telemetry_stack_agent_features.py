# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""T5.1b tests: _agent_feature_properties helper and its wiring in FweTelemetryStack.

Mutant-catching tests:
- M4 (YAML flag not passed to map):
  test_stack_property_map_contains_agent_feature_keys and test_all_five_keys_present
  catch this mutant by asserting each of the five keys is present.  If the helper
  output is not spread into the property map, those keys are absent → test fails ✓

Run from deployment/:
  <venv>/python -m pytest -q -p no:cacheprovider \\
    stacks/tests/test_fwe_telemetry_stack_agent_features.py
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

# Make deployment/ importable
_deployment = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_deployment))

# In a sparse worktree, 'aspects/' may be absent (the worktree only checks out the
# files it needs).  Resolve the main workspace via the .git gitdir reference so that
# 'aspects' can be imported when fwe_telemetry_stack is loaded.
_aspects_dir = _deployment / "aspects"
if not _aspects_dir.is_dir():
    _git_ptr = _deployment.parent / ".git"
    if _git_ptr.is_file():
        # worktree: .git is a file: "gitdir: <abs-path-to-worktree-gitdir>"
        _worktree_gitdir = Path(_git_ptr.read_text().split("gitdir:")[1].strip())
        _main_git  = _worktree_gitdir.parent.parent   # .git/worktrees/xyz → .git
        _main_repo = _main_git.parent                  # .git → repo root
        _fallback  = _main_repo / "deployment"
        if _fallback.is_dir():
            sys.path.append(str(_fallback))   # low-priority: only used for 'aspects'

from stacks.fwe_telemetry_stack import _agent_feature_properties  # noqa: E402


# ── YAML fixtures ──────────────────────────────────────────────────────────────

_YAML_ALL_OFF = """\
features:
  custom_function_examples: false
  named_signal_interface: false
  store_and_forward: false
  obd_pids: false
  include_active_dtcs: false
  uds_dtc_fetch: true
  condition_based_fetch: false
  someip_collection: false
store_and_forward:
  max_partition_bytes: 104857600
  max_car_bytes: 524288000
  forward_records_per_s: 10
  max_time_to_live_seconds: 2592000
"""

_YAML_SNF_ON = """\
features:
  custom_function_examples: false
  named_signal_interface: false
  store_and_forward: true
  obd_pids: false
  include_active_dtcs: false
  uds_dtc_fetch: true
  condition_based_fetch: false
  someip_collection: false
store_and_forward:
  max_partition_bytes: 104857600
  max_car_bytes: 524288000
  forward_records_per_s: 10
  max_time_to_live_seconds: 2592000
"""


def _write_yaml(tmp_path: Path, content: str) -> str:
    p = tmp_path / "fwe_agent.yaml"
    p.write_text(content)
    return str(p)


# ── Helper unit tests ──────────────────────────────────────────────────────────

def test_all_off_gives_false_strings(tmp_path: Path) -> None:
    """All features off → all three feature properties are "false" strings."""
    props = _agent_feature_properties(_write_yaml(tmp_path, _YAML_ALL_OFF))
    assert props["fwe.feature.custom_function_examples"] == "false"
    assert props["fwe.feature.named_signal_interface"]   == "false"
    assert props["fwe.feature.store_and_forward"]        == "false"


def test_store_and_forward_true_gives_true_string(tmp_path: Path) -> None:
    """store_and_forward: true → fwe.feature.store_and_forward == "true".

    M4 MUTANT catch: if the helper is not wired into the property map, the value
    "true" never reaches the Flink app → AgentFeatures.fromParams defaults to off.
    test_stack_property_map_contains_agent_feature_keys catches this at the CDK layer.
    """
    props = _agent_feature_properties(_write_yaml(tmp_path, _YAML_SNF_ON))
    assert props["fwe.feature.store_and_forward"]        == "true"
    assert props["fwe.feature.custom_function_examples"] == "false"
    assert props["fwe.feature.named_signal_interface"]   == "false"


def test_all_six_keys_present(tmp_path: Path) -> None:
    """Helper always returns all six required property keys.

    M4 MUTANT catch: if any key is omitted, the Flink app starts without that
    property and AgentFeatures.fromParams falls back to a default (or throws).
    """
    props = _agent_feature_properties(_write_yaml(tmp_path, _YAML_ALL_OFF))
    for key in (
        "fwe.feature.custom_function_examples",
        "fwe.feature.named_signal_interface",
        "fwe.feature.store_and_forward",
        "fwe.snf.max_partition_bytes",
        "fwe.snf.max_car_bytes",
        "fwe.snf.max_time_to_live_seconds",
        # Stage-4 feature flags (required)
        "fwe.feature.obd_pids",
        "fwe.feature.someip_collection",
        "fwe.feature.uds_dtc_fetch",
        "fwe.feature.condition_based_fetch",
        "fwe.feature.include_active_dtcs",
    ):
        assert key in props, f"expected key {key!r} in helper output"


def test_byte_caps_are_strings(tmp_path: Path) -> None:
    """Byte-cap and time-cap properties are serialised as decimal strings (Flink requires strings)."""
    props = _agent_feature_properties(_write_yaml(tmp_path, _YAML_ALL_OFF))
    assert props["fwe.snf.max_partition_bytes"] == "104857600"
    assert props["fwe.snf.max_car_bytes"]       == "524288000"
    assert props["fwe.snf.max_time_to_live_seconds"] == "2592000"


@pytest.mark.parametrize("old,new,bad_key", [
    ("  store_and_forward: false\n", '  store_and_forward: "false"\n', "features.store_and_forward"),
    ("  custom_function_examples: false\n", '  custom_function_examples: "no"\n', "features.custom_function_examples"),
    ("  named_signal_interface: false\n", "  named_signal_interface: 0\n", "features.named_signal_interface"),
    ("  max_car_bytes: 524288000\n", '  max_car_bytes: "524288000"\n', "store_and_forward.max_car_bytes"),
    ("  max_car_bytes: 524288000\n", "  max_car_bytes: true\n", "store_and_forward.max_car_bytes"),
    ("  max_partition_bytes: 104857600\n", "  max_partition_bytes: 0\n", "store_and_forward.max_partition_bytes"),
    ("  max_time_to_live_seconds: 2592000\n", "  max_time_to_live_seconds: 4294967296\n", "store_and_forward.max_time_to_live_seconds"),
])
def test_non_bool_flag_or_non_int_cap_refuses_synth(tmp_path: Path, old: str, new: str, bad_key: str) -> None:
    """A quoted flag must not reach the Flink app as "true" (review g4-5 cycle 1 W3): the helper refuses it."""
    assert _YAML_ALL_OFF.count(old) == 1
    with pytest.raises(ValueError, match=bad_key):
        _agent_feature_properties(_write_yaml(tmp_path, _YAML_ALL_OFF.replace(old, new)))


# ── CDK stack wiring test ──────────────────────────────────────────────────────

def test_stack_property_map_contains_agent_feature_keys() -> None:
    """CampaignSyncProcessor's property map must include all five agent-feature keys.

    M4 MUTANT catch: if _agent_feature_properties output is NOT spread into the
    property map, these keys are absent from the synthesised template → test fails ✓
    """
    aws_cdk = pytest.importorskip("aws_cdk")
    from aws_cdk import App, Environment  # noqa: E402
    from aws_cdk.assertions import Template  # noqa: E402
    # Re-import in this scope to get the worktree version of FweTelemetryStack
    from stacks.fwe_telemetry_stack import FweTelemetryStack  # noqa: E402

    app = App()
    stack = FweTelemetryStack(
        app, "cms-test-fwe-telemetry",
        env=Environment(account="123456789012", region="us-west-2"),
    )
    template = Template.from_stack(stack)
    apps = template.find_resources("AWS::KinesisAnalyticsV2::Application")
    assert apps, "expected at least one KDA application in synthesised template"

    # Locate the CampaignSyncProcessor app by its PROCESSOR_TYPE property
    target_map: dict | None = None
    for resource in apps.values():
        prop_groups = (
            resource.get("Properties", {})
            .get("ApplicationConfiguration", {})
            .get("EnvironmentProperties", {})
            .get("PropertyGroups", [])
        )
        for pg in prop_groups:
            pm = pg.get("PropertyMap", {})
            if pm.get("PROCESSOR_TYPE") == "CampaignSyncProcessor":
                target_map = pm
                break
        if target_map is not None:
            break

    assert target_map is not None, (
        "CampaignSyncProcessor app not found in synthesised template; "
        "check that the app is defined in FweTelemetryStack"
    )

    # Values, not just keys: each property equals the helper's output for the repo YAML (review g4-5 Suggestion).
    expected = _agent_feature_properties(str(_deployment / "config" / "fwe_agent.yaml"))
    assert set(expected) == {
        "fwe.feature.custom_function_examples",
        "fwe.feature.named_signal_interface",
        "fwe.feature.store_and_forward",
        "fwe.snf.max_partition_bytes",
        "fwe.snf.max_car_bytes",
        "fwe.snf.max_time_to_live_seconds",
        # Stage-4 feature flags
        "fwe.feature.obd_pids",
        "fwe.feature.someip_collection",
        "fwe.feature.uds_dtc_fetch",
        "fwe.feature.condition_based_fetch",
        "fwe.feature.include_active_dtcs",
        # p481 (spec 2026-12-23-fwe-python-custom-functions D4)
        "fwe.feature.python_custom_functions",
    }
    for key, value in expected.items():
        # M4 MUTANT catch: absent key → assertion fails ✓
        assert key in target_map, (
            f"property key {key!r} not in CampaignSyncProcessor property map; "
            "check that _agent_feature_properties output is spread into the property_map dict"
        )
        assert target_map[key] == value, (key, target_map[key], value)


# ── T8.3: _collection_profile_properties and fwe.sample_buffer_cap ──────────

from stacks.fwe_telemetry_stack import _collection_profile_properties  # noqa: E402

_PROFILES_YAML_VALID = """\
limits:
  iot_payload_bytes: 131072
  cms_sample_buffer_cap: 3000
constants:
  bytes_per_sample: 17
"""


def _write_profiles_yaml(tmp_path: Path, content: str) -> str:
    p = tmp_path / "fwe_collection_profiles.yaml"
    p.write_text(content)
    return str(p)


def test_collection_profile_properties_cap_string(tmp_path: Path) -> None:
    """cms_sample_buffer_cap: 3000 → fwe.sample_buffer_cap == '3000' (string for Flink)."""
    props = _collection_profile_properties(_write_profiles_yaml(tmp_path, _PROFILES_YAML_VALID))
    assert props["fwe.sample_buffer_cap"] == "3000"


@pytest.mark.parametrize("bad_yaml,match", [
    # missing key
    ("limits:\n  iot_payload_bytes: 131072\n", "cms_sample_buffer_cap"),
    # bool (true in YAML) — bool is a subclass of int in Python, so must be caught first
    ("limits:\n  cms_sample_buffer_cap: true\n", "positive integer"),
    # quoted string
    ("limits:\n  cms_sample_buffer_cap: '3000'\n", "positive integer"),
    # zero
    ("limits:\n  cms_sample_buffer_cap: 0\n", "positive integer"),
    # negative
    ("limits:\n  cms_sample_buffer_cap: -1\n", "positive integer"),
    # missing limits section
    ("constants:\n  bytes_per_sample: 17\n", "cms_sample_buffer_cap"),
])
def test_collection_profile_properties_bad_value_raises(
        tmp_path: Path, bad_yaml: str, match: str) -> None:
    """Invalid or missing cms_sample_buffer_cap must refuse synth with a clear ValueError."""
    with pytest.raises(ValueError, match=match):
        _collection_profile_properties(_write_profiles_yaml(tmp_path, bad_yaml))


def test_default_constant_matches_yaml() -> None:
    """AgentFeatures.DEFAULT_SAMPLE_BUFFER_CAP must equal limits.cms_sample_buffer_cap in the repo YAML.

    T8.3 Mutant catch: if the constant is changed without updating the YAML (or vice versa),
    the Java validator and the Python estimator use different caps → test fails.
    T8.3 Mutant catch: if the stack writes a different property name (e.g. fwe.snf.sample_buffer_cap),
    the Java side reads DEFAULT_SAMPLE_BUFFER_CAP and the stack-set value never reaches it → test fails.
    """
    import re

    # Read the Java constant from AgentFeatures.java
    java_file = (_deployment.parent / "modules" / "flink" / "src" / "main" / "java"
                 / "com" / "cms" / "telemetry" / "AgentFeatures.java")
    assert java_file.is_file(), f"AgentFeatures.java not found at {java_file}"
    java_text = java_file.read_text()
    m = re.search(r"DEFAULT_SAMPLE_BUFFER_CAP\s*=\s*([\d_]+)", java_text)
    assert m, "DEFAULT_SAMPLE_BUFFER_CAP not found in AgentFeatures.java"
    java_cap = int(m.group(1).replace("_", ""))

    # Read the YAML value
    profiles_yaml = _deployment / "config" / "fwe_collection_profiles.yaml"
    assert profiles_yaml.is_file(), f"fwe_collection_profiles.yaml not found at {profiles_yaml}"
    yaml_cap_props = _collection_profile_properties(str(profiles_yaml))
    yaml_cap = int(yaml_cap_props["fwe.sample_buffer_cap"])

    assert java_cap == yaml_cap, (
        f"AgentFeatures.DEFAULT_SAMPLE_BUFFER_CAP={java_cap} != "
        f"limits.cms_sample_buffer_cap={yaml_cap} in fwe_collection_profiles.yaml"
    )


def test_stack_property_map_contains_sample_buffer_cap() -> None:
    """CampaignSyncProcessor's property map must include fwe.sample_buffer_cap.

    T8.3 Mutant catch: if _collection_profile_properties output is NOT spread into the
    property map, fwe.sample_buffer_cap is absent → test fails ✓
    T8.3 Mutant catch: if the key is written under a different name in the stack,
    the Java AgentFeatures.fromParams never sees it → test fails ✓
    """
    aws_cdk = pytest.importorskip("aws_cdk")
    from aws_cdk import App, Environment
    from aws_cdk.assertions import Template
    from stacks.fwe_telemetry_stack import FweTelemetryStack

    app = App()
    stack = FweTelemetryStack(
        app, "cms-test-fwe-telemetry",
        env=Environment(account="123456789012", region="us-west-2"),
    )
    template = Template.from_stack(stack)
    apps = template.find_resources("AWS::KinesisAnalyticsV2::Application")
    assert apps, "expected at least one KDA application"

    target_map: dict | None = None
    for resource in apps.values():
        for pg in (
            resource.get("Properties", {})
            .get("ApplicationConfiguration", {})
            .get("EnvironmentProperties", {})
            .get("PropertyGroups", [])
        ):
            pm = pg.get("PropertyMap", {})
            if pm.get("PROCESSOR_TYPE") == "CampaignSyncProcessor":
                target_map = pm
                break
        if target_map is not None:
            break

    assert target_map is not None, "CampaignSyncProcessor app not found in synthesised template"

    # Property must be present and match the YAML value
    expected_cap = _collection_profile_properties(
        str(_deployment / "config" / "fwe_collection_profiles.yaml")
    )["fwe.sample_buffer_cap"]

    assert "fwe.sample_buffer_cap" in target_map, (
        "fwe.sample_buffer_cap not in CampaignSyncProcessor property map; "
        "check that _collection_profile_properties output is spread into property_map"
    )
    assert target_map["fwe.sample_buffer_cap"] == expected_cap, (
        f"fwe.sample_buffer_cap {target_map['fwe.sample_buffer_cap']!r} != "
        f"expected {expected_cap!r} from fwe_collection_profiles.yaml"
    )


@pytest.mark.parametrize("key", ["obd_pids", "include_active_dtcs", "uds_dtc_fetch", "condition_based_fetch",
                                 "someip_collection"])
def test_absent_stage4_flag_refuses_synth(tmp_path: Path, key: str) -> None:
    """A stage 4 flag missing from the YAML refuses synth (architect check of T4.2). A default of false for
    uds_dtc_fetch would make the sync processor refuse every live UDS fetch row."""
    text = "\n".join(l for l in _YAML_ALL_OFF.splitlines() if not l.strip().startswith(key + ":")) + "\n"
    assert key not in text
    with pytest.raises(ValueError, match=f"features.{key}"):
        _agent_feature_properties(_write_yaml(tmp_path, text))


def test_uds_dtc_fetch_true_reaches_flink(tmp_path: Path) -> None:
    props = _agent_feature_properties(_write_yaml(tmp_path, _YAML_ALL_OFF))
    assert props["fwe.feature.uds_dtc_fetch"] == "true"


def test_agent_feature_keys_s4_literals_in_agent_features_java() -> None:
    """Each key in _AGENT_FEATURE_KEYS_S4 must appear verbatim as 'fwe.feature.<key>' in AgentFeatures.java.

    This bridges the Python stack constant to the Java literal that fromParams reads.
    If the Java key has a typo (e.g. 'fwe.feature.someip_collectionX'), the literal
    'fwe.feature.someip_collection' disappears from the source → this test fails.
    JM1 and JM2 (key typos in fromParams) would each remove one of these literals.
    """
    import re
    from stacks.fwe_telemetry_stack import _AGENT_FEATURE_KEYS_S4

    java_file = (_deployment.parent / "modules" / "flink" / "src" / "main" / "java"
                 / "com" / "cms" / "telemetry" / "AgentFeatures.java")
    assert java_file.is_file(), f"AgentFeatures.java not found at {java_file}"
    java_text = java_file.read_text()

    for key in _AGENT_FEATURE_KEYS_S4:
        literal = f'"fwe.feature.{key}"'
        assert literal in java_text, (
            f"expected Java string literal {literal} in AgentFeatures.java; "
            "fromParams would silently read a different (or missing) property "
            "and the flag would always be off"
        )


# ── p481: python_custom_functions is optional (absent = false), but must be a YAML boolean ────────────────────

def _repo_yaml_with(tmp_path, transform) -> str:
    import yaml as _y
    cfg = _y.safe_load((_deployment / "config" / "fwe_agent.yaml").read_text())
    transform(cfg["features"])
    p = tmp_path / "fwe_agent.yaml"
    p.write_text(_y.safe_dump(cfg))
    return str(p)


def test_python_flag_absent_reads_false(tmp_path):
    props = _agent_feature_properties(_repo_yaml_with(tmp_path, lambda f: f.pop("python_custom_functions", None)))
    assert props["fwe.feature.python_custom_functions"] == "false"


@pytest.mark.parametrize("val,want", [(True, "true"), (False, "false")])
def test_python_flag_passes_through(tmp_path, val, want):
    props = _agent_feature_properties(_repo_yaml_with(tmp_path, lambda f: f.update(python_custom_functions=val)))
    assert props["fwe.feature.python_custom_functions"] == want


@pytest.mark.parametrize("bad", ["true", "yes", 1])
def test_python_flag_must_be_boolean(tmp_path, bad):
    with pytest.raises(ValueError, match="python_custom_functions"):
        _agent_feature_properties(_repo_yaml_with(tmp_path, lambda f: f.update(python_custom_functions=bad)))
