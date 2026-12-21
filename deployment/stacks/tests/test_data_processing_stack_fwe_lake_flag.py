# SPDX-License-Identifier: Apache-2.0
"""T8.2 / F23.2 (fix C1/W2): ``fwe_lake_enabled_value`` truth table and synthesised stack.

The function lives in ``data_processing_stack.py`` and is modelled after
``lks_sync_enabled_property`` in ``fwe_telemetry_stack.py``. The flag is read
at synth from ``deployment/config/<stage>.env``; the stack no longer accepts a
``fwe_lake_enabled`` kwarg and ``app.py`` no longer reads ``DEPLOY_FWE_LAKE*``
env vars.

Mutants caught (verified before marking F23.2 [x]):

  M-AND-OR  ``and``→``or`` on the region check in ``fwe_lake_enabled_value``
            (home_region == region ``or`` read_stage_bool is not True), so a
            mismatched region sets the flag on:
            ``test_flag_false_in_another_region`` fails.

  M-FLAG-IGN  drop the ``read_stage_bool`` check (function always reads
              ``AWS_REGION`` and returns "true" when present regardless of
              ``FWE_LAKE_ENABLED``):
              ``test_flag_false_without_key``,
              ``test_flag_false_when_stored_false`` fail.

  M-TRUTHY   drop the region equality check — use a truthy check on ``home_region``
             alone (``return "true" if home_region else "false"``), so any non-empty
             ``AWS_REGION`` value in the file gives "true" regardless of whether it
             matches the deployment region:
             ``test_flag_false_in_another_region`` fails.

Run from deployment/:
  <venv>/python -m pytest -q stacks/tests/test_data_processing_stack_fwe_lake_flag.py \\
      stacks/tests/test_fwe_telemetry_stack_lks.py
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

_deployment = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_deployment))

_aspects_dir = _deployment / "aspects"
if not _aspects_dir.is_dir():
    _git_ptr = _deployment.parent / ".git"
    if _git_ptr.is_file():
        _worktree_gitdir = Path(_git_ptr.read_text().split("gitdir:")[1].strip())
        _main_git = _worktree_gitdir.parent.parent
        _main_repo = _main_git.parent
        _fallback = _main_repo / "deployment"
        if _fallback.is_dir():
            sys.path.append(str(_fallback))

os.environ.setdefault("DEPLOYMENT_STAGE", "test")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-west-2")

import stacks._stage_config as stage_config  # noqa: E402
from stacks.data_processing_stack import FWE_LAKE_ENABLED_KEY, fwe_lake_enabled_value  # noqa: E402

_REAL_CONFIG_DIR = Path(__file__).resolve().parents[2] / "config"
_HOME = "AWS_REGION=us-west-2\n"


@pytest.fixture
def config_dir(tmp_path, monkeypatch) -> Path:
    monkeypatch.setattr(stage_config, "CONFIG_DIR", tmp_path)
    return tmp_path


# ---------------------------------------------------------------------------
# Key name constant
# ---------------------------------------------------------------------------

def test_flag_key_name() -> None:
    """M-FLAG-IGN: if the constant changes the stored key is unread."""
    assert FWE_LAKE_ENABLED_KEY == "FWE_LAKE_ENABLED"


# ---------------------------------------------------------------------------
# Truth table over fwe_lake_enabled_value
# ---------------------------------------------------------------------------

def test_flag_false_without_config_file(config_dir: Path) -> None:
    """Absent stage file → "false". M-TRUTHY: would give "false" too but via wrong path."""
    assert fwe_lake_enabled_value("staging", "us-west-2") == "false"


def test_flag_false_without_key(config_dir: Path) -> None:
    """Key absent from file → "false".
    M-FLAG-IGN: without the read_stage_bool check the region match would still
    give "false" here, so this test alone is insufficient — combined with
    test_flag_true_when_stored_true_in_home_region it closes M-FLAG-IGN.
    M-TRUTHY: None is falsy so ``not None`` is True → would skip the region
    check and return "false"; test passes, but see test_flag_false_without_key
    combined with the region tests for why M-TRUTHY is caught.
    """
    (config_dir / "staging.env").write_text(f"DEPLOYMENT_STAGE=staging\n{_HOME}OTHER_FLAG=true\n")
    assert fwe_lake_enabled_value("staging", "us-west-2") == "false"


@pytest.mark.parametrize("line", [
    "FWE_LAKE_ENABLED=true",
    "export FWE_LAKE_ENABLED=TRUE",
    'FWE_LAKE_ENABLED="true"',
])
def test_flag_true_when_stored_true_in_home_region(config_dir: Path, line: str) -> None:
    """M-FLAG-IGN: without the bool check this would pass for wrong reasons.
    Combined with absent-key tests this catches M-FLAG-IGN.
    """
    (config_dir / "staging.env").write_text(f"DEPLOYMENT_STAGE=staging\n{_HOME}{line}\n")
    assert fwe_lake_enabled_value("staging", "us-west-2") == "true"


def test_flag_false_when_stored_false(config_dir: Path) -> None:
    """Explicit false in file → "false". Last assignment wins."""
    (config_dir / "staging.env").write_text(
        f"{_HOME}FWE_LAKE_ENABLED=true\nFWE_LAKE_ENABLED=false\n"
    )
    assert fwe_lake_enabled_value("staging", "us-west-2") == "false"


def test_flag_false_in_another_region(config_dir: Path) -> None:
    """M-AND-OR: ``and``→``or`` on the region check gives "true" for a mismatched region.
    test_flag_false_in_another_region fails: us-west-1 ≠ us-west-2 so the ``or``
    branch returns "true" when it should return "false".
    """
    (config_dir / "staging.env").write_text(f"{_HOME}FWE_LAKE_ENABLED=true\n")
    assert fwe_lake_enabled_value("staging", "ap-northeast-1") == "false"
    assert fwe_lake_enabled_value("staging", "us-east-1") == "false"  # same first segment
    assert fwe_lake_enabled_value("staging", "us-west-1") == "false"
    assert fwe_lake_enabled_value("staging", "us-west-2") == "true"


def test_flag_false_without_home_region(config_dir: Path) -> None:
    """AWS_REGION absent from file → "false" even when flag is on."""
    (config_dir / "staging.env").write_text("FWE_LAKE_ENABLED=true\n")
    assert fwe_lake_enabled_value("staging", "us-west-2") == "false"


def test_flag_reads_its_own_stage_file(config_dir: Path) -> None:
    """staging.env → "true"; prod.env → "false"; other → "false"."""
    (config_dir / "staging.env").write_text(f"{_HOME}FWE_LAKE_ENABLED=true\n")
    (config_dir / "prod.env").write_text("AWS_REGION=us-east-1\nFWE_LAKE_ENABLED=false\n")
    assert fwe_lake_enabled_value("staging", "us-west-2") == "true"
    assert fwe_lake_enabled_value("prod", "us-east-1") == "false"
    assert fwe_lake_enabled_value("other", "us-west-2") == "false"


@pytest.mark.parametrize("value", ["yes", "1", "on", ""])
def test_flag_refuses_other_values(config_dir: Path, value: str) -> None:
    """A typo raises ValueError, failing the synth rather than silently reverting."""
    (config_dir / "staging.env").write_text(f"{_HOME}FWE_LAKE_ENABLED={value}\n")
    with pytest.raises(ValueError, match="FWE_LAKE_ENABLED must be true or false"):
        fwe_lake_enabled_value("staging", "us-west-2")


# ---------------------------------------------------------------------------
# Synth-level tests: stack uses the function's value, not a constant
# ---------------------------------------------------------------------------

def _synth_dp_stack(stage: str, region: str):
    """Synthesize a minimal DataProcessingStack with DEPLOYMENT_STAGE=stage."""
    import aws_cdk as cdk
    from aws_cdk.assertions import Template
    from stacks.data_processing_stack import DataProcessingStack

    app = cdk.App()
    # Set DEPLOYMENT_STAGE so the stack picks up the right stage name.
    old = os.environ.get("DEPLOYMENT_STAGE")
    os.environ["DEPLOYMENT_STAGE"] = stage
    try:
        stack = DataProcessingStack(
            app,
            f"cms-{stage}-data-processing",
            env=cdk.Environment(account="123456789012", region=region),
        )
        return Template.from_stack(stack)
    finally:
        if old is None:
            os.environ.pop("DEPLOYMENT_STAGE", None)
        else:
            os.environ["DEPLOYMENT_STAGE"] = old


def _lambda_fwe_values(tmpl) -> set:
    """Collect all distinct FWE_LAKE_ENABLED values across Lambda functions in the template."""
    funcs = tmpl.find_resources("AWS::Lambda::Function")
    return {
        r["Properties"]["Environment"]["Variables"]["FWE_LAKE_ENABLED"]
        for r in funcs.values()
        if "FWE_LAKE_ENABLED" in r.get("Properties", {}).get("Environment", {}).get("Variables", {})
    }


def test_synth_default_gives_false(config_dir: Path) -> None:
    """With no config file the synthesized Lambda gets FWE_LAKE_ENABLED=false."""
    tmpl = _synth_dp_stack("test", "us-west-2")
    vals = _lambda_fwe_values(tmpl)
    assert vals, "No Lambda with FWE_LAKE_ENABLED found in template"
    assert vals == {"false"}, f"Expected only 'false'; got {vals}"


def test_synth_with_stored_true_gives_true(config_dir: Path) -> None:
    """Stored FWE_LAKE_ENABLED=true in home region → synthesized value is 'true'."""
    (config_dir / "test.env").write_text(f"{_HOME}FWE_LAKE_ENABLED=true\n")
    tmpl = _synth_dp_stack("test", "us-west-2")
    vals = _lambda_fwe_values(tmpl)
    assert vals == {"true"}, f"Expected only 'true'; got {vals}"


def test_synth_in_another_region_keeps_false(config_dir: Path) -> None:
    """Stored true but region ≠ home → synthesized value stays 'false'."""
    (config_dir / "test.env").write_text(f"{_HOME}FWE_LAKE_ENABLED=true\n")
    tmpl = _synth_dp_stack("test", "ap-northeast-1")
    vals = _lambda_fwe_values(tmpl)
    assert vals == {"false"}, f"Expected only 'false' in another region; got {vals}"


def test_synth_refuses_bad_stored_value(config_dir: Path) -> None:
    """A typo in the stored value raises at synth time."""
    import aws_cdk as cdk
    from stacks.data_processing_stack import DataProcessingStack

    (config_dir / "test.env").write_text(f"{_HOME}FWE_LAKE_ENABLED=yes\n")
    old = os.environ.get("DEPLOYMENT_STAGE")
    os.environ["DEPLOYMENT_STAGE"] = "test"
    try:
        with pytest.raises(ValueError, match="FWE_LAKE_ENABLED"):
            DataProcessingStack(
                cdk.App(), "cms-test-data-processing",
                env=cdk.Environment(account="123456789012", region="us-west-2"),
            )
    finally:
        if old is None:
            os.environ.pop("DEPLOYMENT_STAGE", None)
        else:
            os.environ["DEPLOYMENT_STAGE"] = old


# ---------------------------------------------------------------------------
# Committed config: staging.env sets FWE_LAKE_ENABLED=false (turned on at 2b
# deploy step 5 after the lake writer is live). Prod stores nothing yet.
# ---------------------------------------------------------------------------

def test_committed_staging_env_stores_flag_as_true(monkeypatch) -> None:
    """deployment/config/staging.env carries FWE_LAKE_ENABLED=true (2b deploy step 5d, 2026-12-06).

    Without this line a data-processing deploy would revert multi-sample
    acceptance after the lake went live (W2 fix). Step 5 shipped 2b's code with
    the flag false; step 5d turned it on once the lake writer was live.
    """
    monkeypatch.setattr(stage_config, "CONFIG_DIR", _REAL_CONFIG_DIR)
    stored = stage_config.read_stage_bool("staging", FWE_LAKE_ENABLED_KEY)
    assert stored is True, (
        f"deployment/config/staging.env must set {FWE_LAKE_ENABLED_KEY}=true; "
        f"got {stored!r} (None means key is absent)"
    )
    # In the home region the flag evaluates to "true".
    assert fwe_lake_enabled_value("staging", "us-west-2") == "true"
    # Prod must not carry the key at all.
    assert stage_config.read_stage_setting("prod", FWE_LAKE_ENABLED_KEY) is None
