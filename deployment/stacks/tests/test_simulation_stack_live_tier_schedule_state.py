# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The live-tier schedule state survives a deploy that does not pass the flag.

Spec: .kiro/specs/2026-10-04-cms-adp-convergence-stage2, task 6.6 (user note
2026-10-14: "make live_tier_schedules_enabled stick ... a deploy without the flag
keeps the stored value").

The stored value lives in deployment/config/<stage>.env and the stack reads it at
synth, so `make deploy-simulation` and a bare `cdk deploy cms-staging-simulation`
synthesize the same state. An explicit `-c live_tier_schedules_enabled=...`
overrides it for one deploy.

Run (from deployment/):
    mkdir -p ../modules/cms_ui/source/frontend/build && \\
    touch ../modules/cms_ui/source/frontend/build/index.html
    env -u AWS_PROFILE ../.venv/bin/python -m pytest \\
        stacks/tests/test_simulation_stack_live_tier_schedule_state.py -q -p no:cacheprovider
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
_STACKS = _HERE.parent
_DEPLOYMENT = _STACKS.parent
for _d in (str(_DEPLOYMENT), str(_STACKS)):
    if _d not in sys.path:
        sys.path.insert(0, _d)

import stacks._stage_config as stage_config  # noqa: E402

_STAGE = "staging"
_ACCOUNT = "123456789012"
_REGION = "us-west-2"
_PREFIX = f"cms-{_STAGE}"
_KEY = "LIVE_TIER_SCHEDULES_ENABLED"
_STAGING_ENV = _DEPLOYMENT / "config" / "staging.env"


def _synth(context: dict | None = None) -> dict:
    try:
        from aws_cdk import App, Environment
        from stacks.simulation_stack import SimulationStack
    except ImportError as exc:  # pragma: no cover
        pytest.skip(f"aws_cdk unavailable: {exc}")
    os.environ["DEPLOYMENT_STAGE"] = _STAGE
    os.environ["SIM_IMAGE_MODE_CMS_SIM_SERVICE"] = "asset"
    os.environ["SIM_IMAGE_ALLOW_STALE"] = "1"
    os.environ.setdefault("DEPLOY_SIMULATION", "true")
    app = App(context=context or {})
    SimulationStack(app, f"{_PREFIX}-simulation",
                    env=Environment(account=_ACCOUNT, region=_REGION))
    return json.loads(json.dumps(
        app.synth().get_stack_by_name(f"{_PREFIX}-simulation").template))


def _schedule_states(t: dict) -> dict[str, str]:
    out = {}
    for v in t["Resources"].values():
        if v["Type"] == "AWS::Scheduler::Schedule":
            out[v["Properties"]["Name"]] = v["Properties"]["State"]
    return out


def _alarm_names(t: dict) -> list[str]:
    return [v["Properties"].get("AlarmName") or "" for v in t["Resources"].values()
            if v["Type"] == "AWS::CloudWatch::Alarm"]


def _require_staging_env() -> None:
    # The file is publish-excluded; only a public checkout (no .publish-exclude) may lack it.
    if not _STAGING_ENV.is_file():
        if (_DEPLOYMENT.parent / ".publish-exclude").is_file():
            pytest.fail("deployment/config/staging.env is missing from an internal checkout")
        pytest.skip("deployment/config/staging.env absent (publish-excluded)")


@pytest.fixture
def real_config_dir(monkeypatch):
    """Use the committed deployment/config directory (another test may have patched it)."""
    monkeypatch.setattr(stage_config, "CONFIG_DIR", _DEPLOYMENT / "config")


# ── the committed staging config ────────────────────────────────────────────────

def test_committed_staging_config_stores_schedules_on(real_config_dir):
    _require_staging_env()
    assert stage_config.read_stage_bool("staging", _KEY) is True


def test_committed_prod_and_clean_deploy_configs_store_nothing(real_config_dir):
    for stage in ("prod", "clean-deploy"):
        assert stage_config.read_stage_setting(stage, _KEY) is None, stage


def test_cdk_json_context_never_sets_the_flag():
    """cdk.json context reaches every deploy as if passed with -c, so a key there would
    override the stored value on every deploy, in every stage (review sticky c1 S3)."""
    ctx = json.loads((_DEPLOYMENT / "cdk.json").read_text()).get("context", {})
    assert "live_tier_schedules_enabled" not in ctx


def test_staging_synth_without_the_flag_keeps_the_schedules_on(real_config_dir):
    """THE pin: no -c flag (a bare cdk deploy, or a make target that omits it) and the
    stored value turns both schedules on, with their heartbeat alarms."""
    _require_staging_env()
    t = _synth()
    assert _schedule_states(t) == {
        f"{_PREFIX}-live-tier-plan": "ENABLED",
        f"{_PREFIX}-live-tier-dispatch": "ENABLED",
    }
    names = _alarm_names(t)
    assert any("lt-dispatcher-heartbeat" in n for n in names), names
    assert any("lt-planner-heartbeat" in n for n in names), names


def test_explicit_flag_false_overrides_the_stored_value(real_config_dir):
    _require_staging_env()
    t = _synth({"live_tier_schedules_enabled": "false"})
    assert set(_schedule_states(t).values()) == {"DISABLED"}
    assert not any("heartbeat" in n for n in _alarm_names(t))


def test_stored_false_keeps_them_off(tmp_path, monkeypatch):
    (tmp_path / "staging.env").write_text(f"{_KEY}=false\n")
    monkeypatch.setattr(stage_config, "CONFIG_DIR", tmp_path)
    t = _synth()
    assert set(_schedule_states(t).values()) == {"DISABLED"}


def test_a_bad_stored_value_fails_the_synth(tmp_path, monkeypatch):
    (tmp_path / "staging.env").write_text(f"{_KEY}=yes\n")
    monkeypatch.setattr(stage_config, "CONFIG_DIR", tmp_path)
    with pytest.raises(ValueError, match=_KEY):
        _synth()


# ── the reader ─────────────────────────────────────────────────────────────────

def test_reader_last_assignment_wins_like_the_shell(tmp_path, monkeypatch):
    (tmp_path / "staging.env").write_text(
        f"# {_KEY}=false in a comment is ignored\n{_KEY}=false\nOTHER=1\n{_KEY}=\"true\"\n")
    monkeypatch.setattr(stage_config, "CONFIG_DIR", tmp_path)
    assert stage_config.read_stage_setting("staging", _KEY) == "true"
    assert stage_config.read_stage_bool("staging", _KEY) is True


def test_reader_ignores_other_keys_with_the_same_prefix(tmp_path, monkeypatch):
    (tmp_path / "staging.env").write_text(f"{_KEY}_EXTRA=true\nX{_KEY}=true\n")
    monkeypatch.setattr(stage_config, "CONFIG_DIR", tmp_path)
    assert stage_config.read_stage_setting("staging", _KEY) is None


def test_reader_reads_export_lines_like_the_shell(tmp_path, monkeypatch):
    """`export KEY=value` assigns KEY when the shell sources the file (review sticky c1 W1):
    a later `export KEY=false` must turn the schedules off, not be skipped."""
    monkeypatch.setattr(stage_config, "CONFIG_DIR", tmp_path)
    (tmp_path / "staging.env").write_text(f"{_KEY}=true\nexport {_KEY}=false\n")
    assert stage_config.read_stage_bool("staging", _KEY) is False
    (tmp_path / "prod.env").write_text(f"export {_KEY}=true\n")
    assert stage_config.read_stage_bool("prod", _KEY) is True


def test_reader_returns_none_for_a_missing_file_or_an_odd_stage(tmp_path, monkeypatch):
    config = tmp_path / "config"
    config.mkdir()
    monkeypatch.setattr(stage_config, "CONFIG_DIR", config)
    assert stage_config.read_stage_setting("staging", _KEY) is None
    # A stage string must never reach a file outside CONFIG_DIR.
    (tmp_path / "outside.env").write_text(f"{_KEY}=true\n")
    assert (config / "../outside.env").is_file()
    for stage in ("../outside", "", "Staging", "staging/../../outside"):
        assert stage_config.read_stage_setting(stage, _KEY) is None, stage
