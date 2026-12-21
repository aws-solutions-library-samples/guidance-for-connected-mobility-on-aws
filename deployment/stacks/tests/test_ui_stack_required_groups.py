# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Synth guards: every Cognito group that the CMS codebase requires must be in the pool.

Covers:
  1. All groups referenced in source code and config are present in the template.
  2. The three new groups (ConnectedServicesGroup, SubscriberGroup, DispatcherGroup)
     have correct logical IDs, Retain policies, same UserPool Ref as platform-admin,
     no Precedence, no RoleArn.
  3. No two groups in the template share a GroupName.

Run from deployment/:
    .venv/bin/python -m pytest stacks/tests/test_ui_stack_required_groups.py -q

Issue: 2026-12-08-cs-groups-not-in-cdk
"""
from __future__ import annotations

import ast
import json
import os
import re
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_STACKS = _HERE.parent
_DEPLOYMENT = _STACKS.parent
_REPO = _DEPLOYMENT.parent
for _d in (str(_DEPLOYMENT), str(_STACKS)):
    if _d not in sys.path:
        sys.path.insert(0, _d)

import pytest

_STAGE = "staging"
_ACCOUNT = "123456789012"
_PRIMARY_REGION = "us-west-2"
_UI_STACK = f"cms-{_STAGE}-ui"


@pytest.fixture(scope="module")
def ui_template() -> dict:
    from aws_cdk import App, Environment
    from stacks.ui_stack import UIStack  # noqa: PLC0415

    os.environ["DEPLOYMENT_STAGE"] = _STAGE
    os.environ.setdefault("DRIVER_SELF_GUARD_ENABLED", "true")
    app = App(context={})
    UIStack(app, _UI_STACK, env=Environment(account=_ACCOUNT, region=_PRIMARY_REGION))
    raw = app.synth().get_stack_by_name(_UI_STACK).template
    return json.loads(json.dumps(raw))


def _of_type(template: dict, cfn_type: str) -> dict:
    return {k: v for k, v in template["Resources"].items() if v["Type"] == cfn_type}


# ---------------------------------------------------------------------------
# Source-code group extraction helpers
# ---------------------------------------------------------------------------

_GROUP_NAME_RE = re.compile(r"^_?[A-Z0-9_]*GROUPS?$")


def _str_constants_from_node(node: ast.expr) -> set[str]:
    """Extract string constants from a str, set/frozenset({...}), or tuple literal.

    Skips elements that are Names (they resolve to already-captured constants).
    """
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return {node.value}

    # frozenset({...}) or set({...})
    if isinstance(node, ast.Call):
        func = node.func
        fname = ""
        if isinstance(func, ast.Name):
            fname = func.id
        elif isinstance(func, ast.Attribute):
            fname = func.attr
        if fname in ("frozenset", "set") and len(node.args) == 1:
            arg = node.args[0]
            if isinstance(arg, ast.Set):
                return {
                    elt.value
                    for elt in arg.elts
                    if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
                }

    # {str, ...} set literal
    if isinstance(node, ast.Set):
        return {
            elt.value
            for elt in node.elts
            if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
        }

    # (str, ...) tuple literal
    if isinstance(node, ast.Tuple):
        return {
            elt.value
            for elt in node.elts
            if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
        }

    return set()


def _py_module_group_names(path: Path) -> set[str]:
    """Return every string found in module-level assignments matching GROUP(S)? pattern."""
    src = path.read_text(encoding="utf-8")
    tree = ast.parse(src, filename=str(path))
    names: set[str] = set()
    for node in ast.iter_child_nodes(tree):  # module-level only
        if isinstance(node, ast.Assign):
            targets, value = node.targets, node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets, value = [node.target], node.value  # `_X_GROUPS: frozenset[str] = ...`
        else:
            continue
        for target in targets:
            if isinstance(target, ast.Name) and _GROUP_NAME_RE.match(target.id):
                names |= _str_constants_from_node(value)
    return names


def _ts_connected_services_group() -> set[str]:
    """Read CONNECTED_SERVICES_GROUP from connected_services_ui/src/auth.ts."""
    auth_ts = _REPO / "modules" / "connected_services_ui" / "src" / "auth.ts"
    text = auth_ts.read_text(encoding="utf-8")
    matches = re.findall(r'export\s+const\s+CONNECTED_SERVICES_GROUP\s*=\s*"([^"]+)"', text)
    return set(matches)


def _env_groups(env_file: Path) -> set[str]:
    """Return group names from INTERNAL_AUTO_ASSIGN_GROUP and EXTERNAL_SELF_SIGNUP_GROUP."""
    names: set[str] = set()
    text = env_file.read_text(encoding="utf-8")
    for key in ("INTERNAL_AUTO_ASSIGN_GROUP", "EXTERNAL_SELF_SIGNUP_GROUP"):
        m = re.search(rf"^{key}=(.+)$", text, re.MULTILINE)
        if m:
            for part in m.group(1).strip().split(","):
                v = part.strip()
                if v:
                    names.add(v)
    return names


def _required_group_names() -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    """Build two dicts of {source_label: set_of_group_names}.

    Returns (must_have_names, may_be_empty):
    - must_have_names: fixed named files that MUST each yield ≥1 name; a moved
      constant makes the guard assertion fail instead of passing vacuously.
    - may_be_empty: glob-matched handlers that may legitimately have no group
      constants (e.g. a listener that does no authorization).
    """
    must: dict[str, set[str]] = {}
    may_empty: dict[str, set[str]] = {}

    fi_auth = _REPO / "services" / "fleet_intelligence" / "_auth.py"
    must["fleet_intelligence/_auth.py"] = _py_module_group_names(fi_auth)

    main_api = (
        _REPO / "modules" / "cms_ui" / "source" / "handlers" / "main_api" / "index.py"
    )
    must["main_api/index.py"] = _py_module_group_names(main_api)

    commands = _REPO / "services" / "commands" / "commands_lambda.py"
    must["commands/commands_lambda.py"] = _py_module_group_names(commands)

    dp_api = _REPO / "services" / "data_processing" / "lambda" / "data_processing_api.py"
    must["data_processing/lambda/data_processing_api.py"] = _py_module_group_names(dp_api)

    sub_root = _REPO / "services" / "connectors" / "subscriptions"
    for handler in sorted(sub_root.glob("*/handler.py")):
        label = f"subscriptions/{handler.parent.name}/handler.py"
        may_empty[label] = _py_module_group_names(handler)

    must["connected_services_ui/src/auth.ts"] = _ts_connected_services_group()

    # The OTA API's persona constants (SDV OTA v1a D19, T7.1): not *_GROUP-named, so read by name.
    ota_tree = ast.parse((_REPO / "services" / "ota" / "approvals.py").read_text(encoding="utf-8"))
    must["ota/approvals.py"] = {
        n.value.value for n in ota_tree.body
        if isinstance(n, ast.Assign) and isinstance(n.value, ast.Constant) and isinstance(n.value.value, str)
        and any(isinstance(t, ast.Name) and t.id in ("SW_RELEASE_MANAGER", "OTA_CAMPAIGN_OPERATOR")
                for t in n.targets)}
    assert len(must["ota/approvals.py"]) == 2, must["ota/approvals.py"]

    config = _REPO / "deployment" / "config"
    must["config/staging.env"] = _env_groups(config / "staging.env")
    must["config/prod.env"] = _env_groups(config / "prod.env")

    return must, may_empty


# ---------------------------------------------------------------------------
# Test 1: every group the codebase requires exists in the template
# ---------------------------------------------------------------------------


def test_all_required_groups_in_template(ui_template: dict) -> None:
    """Every Cognito group referenced in source or config must exist in the template.

    Builds the required set from live source (not a hand-maintained list), so a moved
    or added constant will fail the test rather than drifting silently.
    """
    groups_map = _of_type(ui_template, "AWS::Cognito::UserPoolGroup")
    template_group_names: set[str] = {
        v["Properties"]["GroupName"] for v in groups_map.values()
    }

    must, may_empty = _required_group_names()

    # Fixed named files MUST each yield at least one name — guards against a moved
    # constant making the test vacuously pass.
    for label, names in must.items():
        assert names, (
            f"Source {label!r} yielded no group names — constant may have moved or "
            "been renamed; fix the extractor rather than deleting this check."
        )

    union: set[str] = set()
    for names in must.values():
        union |= names
    handler_names: set[str] = set()
    for names in may_empty.values():
        handler_names |= names
    # The subscription handlers as a whole must still yield both of their groups, so a moved
    # directory or a renamed constant can't drop `subscriber` from the required set unseen.
    assert len(may_empty) >= 6, f"subscriptions handler glob found only {sorted(may_empty)}"
    assert {"subscriber", "connected-services"} <= handler_names, (
        f"subscriptions handlers yielded {sorted(handler_names)}; the extractor no longer sees "
        "_SUBSCRIBER_GROUP / _OPERATOR_GROUP"
    )
    union |= handler_names

    missing = union - template_group_names
    assert not missing, (
        f"Groups required by source but absent from the template: {sorted(missing)}. "
        "Add them to deployment/stacks/ui_stack.py."
    )


# ---------------------------------------------------------------------------
# Test 2: the three new groups have the correct shape
# ---------------------------------------------------------------------------

_NEW_GROUPS = {
    "ConnectedServicesGroup": "connected-services",
    "SubscriberGroup": "subscriber",
    "DispatcherGroup": "dispatcher",
    "OtaSwReleaseManagerGroup": "sw-release-manager",       # SDV OTA v1a T7.1
    "OtaCampaignOperatorGroup": "ota-campaign-operator",
}


def test_new_groups_logical_ids_and_shape(ui_template: dict) -> None:
    """ConnectedServicesGroup, SubscriberGroup, DispatcherGroup must exist as exact
    logical IDs, have DeletionPolicy=Retain, UpdateReplacePolicy=Retain, the same
    UserPoolId Ref as platform-admin, and no Precedence or RoleArn.

    Mutation D3 (rename DispatcherGroup→DispatchGroup) causes the logical-ID check to
    fail.  Mutation D2 (drop RETAIN DeletionPolicy) causes the policy check to fail.
    """
    resources = ui_template["Resources"]

    # Find the Ref used by platform-admin so we can assert the new groups match
    pa_ref: str | None = None
    for v in _of_type(ui_template, "AWS::Cognito::UserPoolGroup").values():
        if v["Properties"].get("GroupName") == "platform-admin":
            uid = v["Properties"]["UserPoolId"]
            assert isinstance(uid, dict) and "Ref" in uid, (
                f"platform-admin UserPoolId is not a Ref: {uid!r}"
            )
            pa_ref = uid["Ref"]
            break
    assert pa_ref is not None, "Could not find platform-admin group in template"

    for logical_id, expected_name in _NEW_GROUPS.items():
        assert logical_id in resources, (
            f"Logical ID {logical_id!r} not found in template Resources. "
            "Expected exact CDK construct ID as CloudFormation logical ID."
        )
        entry = resources[logical_id]
        assert entry["Type"] == "AWS::Cognito::UserPoolGroup", (
            f"{logical_id}: unexpected Type {entry['Type']!r}"
        )
        props = entry["Properties"]

        assert props.get("GroupName") == expected_name, (
            f"{logical_id}: GroupName={props.get('GroupName')!r}, expected {expected_name!r}"
        )

        dp = entry.get("DeletionPolicy")
        urp = entry.get("UpdateReplacePolicy")
        assert dp == "Retain", (
            f"{logical_id}: DeletionPolicy={dp!r}; expected Retain"
        )
        assert urp == "Retain", (
            f"{logical_id}: UpdateReplacePolicy={urp!r}; expected Retain"
        )

        uid = props["UserPoolId"]
        assert isinstance(uid, dict) and uid.get("Ref") == pa_ref, (
            f"{logical_id}: UserPoolId={uid!r}; expected {{Ref: {pa_ref!r}}}"
        )

        assert "Precedence" not in props, (
            f"{logical_id}: unexpected Precedence={props['Precedence']!r}"
        )
        assert "RoleArn" not in props, (
            f"{logical_id}: unexpected RoleArn={props['RoleArn']!r}"
        )


# ---------------------------------------------------------------------------
# Test 3: no two groups share a GroupName
# ---------------------------------------------------------------------------


def test_no_duplicate_group_names(ui_template: dict) -> None:
    """Every GroupName in the template must be unique.

    Mutation D6 (change ProductEngineerGroup's group_name to 'connected-services')
    causes this test to fail.
    """
    groups = _of_type(ui_template, "AWS::Cognito::UserPoolGroup")
    names: list[str] = [v["Properties"]["GroupName"] for v in groups.values()]
    seen: set[str] = set()
    duplicates: set[str] = set()
    for name in names:
        if name in seen:
            duplicates.add(name)
        seen.add(name)
    assert not duplicates, (
        f"Duplicate GroupNames in template: {sorted(duplicates)}"
    )
