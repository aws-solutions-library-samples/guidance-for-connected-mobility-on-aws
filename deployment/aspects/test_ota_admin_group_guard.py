"""Security g7a c1 W1: synth refuses an OTA admin group that internal auto-provisioning assigns.

The OTA admin group (SDV spec D34) can alone sign a release and start a rollout; auto-provisioning re-adds its
groups on every federated sign-in. Pure-function tests, offline (``tmp_path`` for the stage env file), plus checks
against the real ``config/staging.env`` / ``prod.env`` so the shipped config is what's tested.
"""

from __future__ import annotations

import os

import pytest

from aspects.provisioning_guards import (
    _require_ota_admin_group_not_auto_assigned,
    _stage_env_values,
)

_REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
_ON = {"CMS_ENABLE_INTERNAL_AUTO_PROVISIONING": "true", "INTERNAL_AUTO_ASSIGN_GROUP": "platform-admin,connected-services"}


def _repo_with(tmp_path, stage: str, text: str) -> str:
    (tmp_path / "deployment" / "config").mkdir(parents=True)
    (tmp_path / "deployment" / "config" / f"{stage}.env").write_text(text)
    return str(tmp_path)


def _empty_repo(tmp_path) -> str:
    (tmp_path / "deployment").mkdir()
    return str(tmp_path)


@pytest.mark.parametrize("group", ["platform-admin", "connected-services"])
def test_auto_assigned_group_fails_synth(tmp_path, group):
    with pytest.raises(ValueError) as e:
        _require_ota_admin_group_not_auto_assigned(stage_name="staging", ota_admin_group=group, environ=_ON,
                                                   context_enabled=None, repo_root=_empty_repo(tmp_path))
    assert f"OTA admin group {group!r} is auto-assigned" in str(e.value)
    assert "otaAdminGroup" in str(e.value)


def test_hand_managed_group_passes(tmp_path):
    _require_ota_admin_group_not_auto_assigned(stage_name="staging", ota_admin_group="ota-admin", environ=_ON,
                                               context_enabled=None, repo_root=_empty_repo(tmp_path))


def test_gate_off_everywhere_passes(tmp_path):
    env = dict(_ON, CMS_ENABLE_INTERNAL_AUTO_PROVISIONING="false")
    _require_ota_admin_group_not_auto_assigned(stage_name="staging", ota_admin_group="platform-admin", environ=env,
                                               context_enabled=None, repo_root=_empty_repo(tmp_path))


def test_spaces_in_the_list_still_match(tmp_path):
    env = dict(_ON, INTERNAL_AUTO_ASSIGN_GROUP=" connected-services , platform-admin ")
    with pytest.raises(ValueError):
        _require_ota_admin_group_not_auto_assigned(stage_name="prod", ota_admin_group="platform-admin", environ=env,
                                                   context_enabled=None, repo_root=_empty_repo(tmp_path))


def test_stage_file_checked_when_environment_is_empty(tmp_path):
    """A bare `cdk deploy` that never sourced config/<stage>.env is still checked against it."""
    root = _repo_with(tmp_path, "staging", "INTERNAL_AUTO_ASSIGN_GROUP=platform-admin\n"
                                           "CMS_ENABLE_INTERNAL_AUTO_PROVISIONING=true\n")
    with pytest.raises(ValueError):
        _require_ota_admin_group_not_auto_assigned(stage_name="staging", ota_admin_group="platform-admin",
                                                   environ={}, context_enabled=None, repo_root=root)


def test_environment_and_file_are_unioned(tmp_path):
    """The environment can't hide a group the file assigns, nor turn the file's gate off."""
    root = _repo_with(tmp_path, "staging", "INTERNAL_AUTO_ASSIGN_GROUP=ota-admin\n"
                                           "CMS_ENABLE_INTERNAL_AUTO_PROVISIONING=true\n")
    env = {"INTERNAL_AUTO_ASSIGN_GROUP": "platform-admin", "CMS_ENABLE_INTERNAL_AUTO_PROVISIONING": "false"}
    with pytest.raises(ValueError):
        _require_ota_admin_group_not_auto_assigned(stage_name="staging", ota_admin_group="ota-admin",
                                                   environ=env, context_enabled=None, repo_root=root)


@pytest.mark.parametrize("stage", ["", "dev", "local", "test"])
def test_dev_stages_exempt(tmp_path, stage):
    _require_ota_admin_group_not_auto_assigned(stage_name=stage, ota_admin_group="platform-admin", environ=_ON,
                                               context_enabled=None, repo_root=_empty_repo(tmp_path))


def test_unknown_stage_is_checked(tmp_path):
    with pytest.raises(ValueError):
        _require_ota_admin_group_not_auto_assigned(stage_name="staging2", ota_admin_group="platform-admin",
                                                   environ=_ON, context_enabled=None, repo_root=_empty_repo(tmp_path))


def test_stage_env_values_parses_plain_lines(tmp_path):
    root = _repo_with(tmp_path, "staging", "# OTA_ADMIN_GROUP=commented\nexport OTA_ADMIN_GROUP=\"ota-admin\"\n"
                                           "OTHER=x\n")
    assert _stage_env_values("staging", ("OTA_ADMIN_GROUP",), root) == {"OTA_ADMIN_GROUP": "ota-admin"}
    assert _stage_env_values("../etc", ("OTA_ADMIN_GROUP",), root) == {}


# ── The shipped config ───────────────────────────────────────────────────────


@pytest.mark.parametrize("stage", ["staging", "prod"])
def test_shipped_stage_config_names_a_hand_managed_group(stage):
    values = _stage_env_values(stage, ("OTA_ADMIN_GROUP",), _REPO)
    assert values.get("OTA_ADMIN_GROUP") == "ota-admin"
    _require_ota_admin_group_not_auto_assigned(stage_name=stage, ota_admin_group="ota-admin", environ={},
                                               context_enabled=None, repo_root=_REPO)


@pytest.mark.parametrize("stage", ["staging", "prod"])
def test_shipped_stage_config_refuses_the_default(stage):
    """The default `platform-admin` is auto-assigned on our staging and prod pools, so it must fail synth there."""
    with pytest.raises(ValueError):
        _require_ota_admin_group_not_auto_assigned(stage_name=stage, ota_admin_group="platform-admin", environ={},
                                                   context_enabled=None, repo_root=_REPO)


# ── The CDK context key alone (prompt 375) ───────────────────────────────────
#
# The UI stack builds the provisioning Lambda from `-c cms.enable_internal_auto_provisioning`, not from the
# environment. A fork that enables it by context alone, with the default OTA admin group `platform-admin` in
# INTERNAL_AUTO_ASSIGN_GROUP, must be refused although neither the environment nor its stage file sets the gate.

_GROUP_ONLY = {"INTERNAL_AUTO_ASSIGN_GROUP": "platform-admin"}


@pytest.mark.parametrize("value", [True, "true", "1", "TRUE", " true "])
def test_context_key_alone_enables_the_check(tmp_path, value):
    with pytest.raises(ValueError) as e:
        _require_ota_admin_group_not_auto_assigned(stage_name="acme", ota_admin_group="platform-admin",
                                                   environ=_GROUP_ONLY, context_enabled=value,
                                                   repo_root=_empty_repo(tmp_path))
    assert "OTA admin group 'platform-admin' is auto-assigned" in str(e.value)


def test_context_key_alone_with_the_group_only_in_the_stage_file(tmp_path):
    root = _repo_with(tmp_path, "acme", "INTERNAL_AUTO_ASSIGN_GROUP=platform-admin\n")
    with pytest.raises(ValueError):
        _require_ota_admin_group_not_auto_assigned(stage_name="acme", ota_admin_group="platform-admin",
                                                   environ={}, context_enabled="true", repo_root=root)


@pytest.mark.parametrize("value", [None, False, "false", "0", ""])
def test_context_key_off_and_nothing_else_passes(tmp_path, value):
    _require_ota_admin_group_not_auto_assigned(stage_name="acme", ota_admin_group="platform-admin",
                                               environ=_GROUP_ONLY, context_enabled=value,
                                               repo_root=_empty_repo(tmp_path))


def test_context_key_alone_with_a_hand_managed_group_passes(tmp_path):
    _require_ota_admin_group_not_auto_assigned(stage_name="acme", ota_admin_group="ota-admin",
                                               environ=_GROUP_ONLY, context_enabled="true",
                                               repo_root=_empty_repo(tmp_path))


def test_context_false_cannot_turn_off_an_environment_gate(tmp_path):
    env = dict(_GROUP_ONLY, CMS_ENABLE_INTERNAL_AUTO_PROVISIONING="true")
    with pytest.raises(ValueError):
        _require_ota_admin_group_not_auto_assigned(stage_name="acme", ota_admin_group="platform-admin",
                                                   environ=env, context_enabled="false",
                                                   repo_root=_empty_repo(tmp_path))


def test_context_enabled_is_a_required_argument():
    """A caller that forgets the context value fails with TypeError instead of silently skipping it."""
    import inspect
    param = inspect.signature(_require_ota_admin_group_not_auto_assigned).parameters["context_enabled"]
    assert param.default is inspect.Parameter.empty
    assert param.kind is inspect.Parameter.KEYWORD_ONLY


def test_app_passes_the_ui_stacks_context_key_into_the_guard():
    """`app.py` passes exactly the context key the UI stack gates the provisioning Lambda on.

    A full `app.py` run needs built assets (Flink JARs), so the wiring is pinned from the source: the call's
    `context_enabled` must be `app.node.try_get_context("<key>")`, and `<key>` must be the key `ui_stack.py` reads.
    """
    import ast
    import re

    app_src = open(os.path.join(_REPO, "deployment", "app.py"), encoding="utf-8").read()
    calls = [n for n in ast.walk(ast.parse(app_src))
             if isinstance(n, ast.Call) and getattr(n.func, "id", None) == "_require_ota_admin_group_not_auto_assigned"]
    assert len(calls) == 1, "app.py must call the OTA admin group guard exactly once"
    kw = {k.arg: k.value for k in calls[0].keywords}
    assert "context_enabled" in kw, "app.py doesn't pass the context gate into the guard"
    value = kw["context_enabled"]
    assert isinstance(value, ast.Call) and ast.unparse(value.func) == "app.node.try_get_context", ast.unparse(value)
    assert len(value.args) == 1 and isinstance(value.args[0], ast.Constant)
    key = value.args[0].value

    ui_src = open(os.path.join(_REPO, "deployment", "stacks", "ui_stack.py"), encoding="utf-8").read()
    ui_keys = re.findall(r'try_get_context\(\s*"([^"]+)"\s*\)\s*in\s*\(True, "true", "1"\)', ui_src)
    assert key == "cms.enable_internal_auto_provisioning" and key in ui_keys, (key, ui_keys)
