# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""No sign-in trigger may assign a module-owned group (platform split R1; security review p464 R1 W1).

Run: ``cd deployment && .venv/bin/python -m pytest tests/test_module_group_guard.py -q``
"""
import ast
import json
import sys
from pathlib import Path

import pytest

DEPLOYMENT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(DEPLOYMENT))

from aspects.provisioning_guards import (  # noqa: E402
    _require_module_groups_not_auto_assigned,
    module_group_names,
)

KEYS = ("INTERNAL_AUTO_ASSIGN_GROUP", "EXTERNAL_SELF_SIGNUP_GROUP")


def _repo(tmp_path, stage_file=""):
    (tmp_path / "deployment" / "config").mkdir(parents=True)
    (tmp_path / "deployment" / "config" / "staging.env").write_text(stage_file)
    return str(tmp_path)


def _check(tmp_path, environ=None, stage_file="", groups=("connectivity-admin",), stage="staging"):
    _require_module_groups_not_auto_assigned(stage_name=stage, environ=environ or {}, module_groups=list(groups),
                                             repo_root=_repo(tmp_path, stage_file))


def test_shipped_contract_lists_connectivity_admin():
    assert "connectivity-admin" in module_group_names()


def test_missing_contract_fails_closed(tmp_path):
    with pytest.raises(ValueError, match="make init"):
        module_group_names(str(tmp_path / "absent.json"))
    (tmp_path / "bad.json").write_text("{}")
    with pytest.raises(ValueError):
        module_group_names(str(tmp_path / "bad.json"))
    (tmp_path / "dict.json").write_text(json.dumps({"groups": {"connectivity-admin": {"kind": "module"}}}))
    with pytest.raises(ValueError, match="not a list"):
        module_group_names(str(tmp_path / "dict.json"))


def test_names_only_module_kind(tmp_path):
    path = tmp_path / "c.json"
    path.write_text(json.dumps({"groups": [{"name": "a", "kind": "cdk"}, {"name": "b", "kind": "external"},
                                           {"name": "c", "kind": "module", "module": "sdv"}]}))
    assert module_group_names(str(path)) == ["c"]


@pytest.mark.parametrize("key", KEYS)
@pytest.mark.parametrize("value", ["connectivity-admin", "platform-admin,connectivity-admin",
                                   " platform-admin , connectivity-admin "])
def test_refused_from_the_environment(tmp_path, key, value):
    with pytest.raises(ValueError, match=key):
        _check(tmp_path, environ={key: value})


@pytest.mark.parametrize("key", KEYS)
def test_refused_from_the_stage_file(tmp_path, key):
    with pytest.raises(ValueError, match=key):
        _check(tmp_path, stage_file=f"# comment\nexport {key}=platform-admin,connectivity-admin\n")


@pytest.mark.parametrize("stage", ["dev", "staging", "prod", "anything"])
def test_no_stage_exemption_and_no_enable_flag_needed(tmp_path, stage):
    with pytest.raises(ValueError):
        _check(tmp_path, environ={"INTERNAL_AUTO_ASSIGN_GROUP": "connectivity-admin"}, stage=stage)


def test_core_groups_pass(tmp_path):
    _check(tmp_path, environ={"INTERNAL_AUTO_ASSIGN_GROUP": "platform-admin,connected-services",
                              "EXTERNAL_SELF_SIGNUP_GROUP": "fleet-guest"},
           stage_file="INTERNAL_AUTO_ASSIGN_GROUP=platform-admin\nEXTERNAL_SELF_SIGNUP_GROUP=fleet-guest\n")


def test_shipped_stage_files_pass():
    groups = module_group_names()
    for env_file in sorted((DEPLOYMENT / "config").glob("*.env")):
        _require_module_groups_not_auto_assigned(stage_name=env_file.stem, environ={}, module_groups=groups)


def test_app_calls_the_guard_with_the_contract_list():
    tree = ast.parse((DEPLOYMENT / "app.py").read_text())
    calls = [s.value for s in tree.body if isinstance(s, ast.Expr) and isinstance(s.value, ast.Call)
             and getattr(s.value.func, "id", None) == "_require_module_groups_not_auto_assigned"]
    assert len(calls) == 1, "app.py needs exactly one top-level guard call"
    kw = {k.arg: k.value for k in calls[0].keywords}
    assert isinstance(kw["stage_name"], ast.Name) and kw["stage_name"].id == "DEPLOYMENT_STAGE"
    groups = kw["module_groups"]
    assert isinstance(groups, ast.Call) and getattr(groups.func, "id", None) == "module_group_names" \
        and not groups.args and not groups.keywords
    env = kw["environ"]
    assert isinstance(env, ast.Call) and ast.unparse(env) == "dict(os.environ)"
