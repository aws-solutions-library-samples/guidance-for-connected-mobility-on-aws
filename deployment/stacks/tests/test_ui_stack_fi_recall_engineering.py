# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The FI role's Glue read on the engineering tables ADP's recall views read (FI stage D 9.3).

Since stage D 9.1 (ADP ``9bb82e96``,
``platform-foundation/source/data-products/recall_campaigns/views/``),
``recall_campaigns_received`` unions ``adp_{stage}_engineering.recall_campaigns_issued`` and
``recall_vehicle_status`` joins it and ``vehicle_build_components`` (the lot rule);
``recall_fleet_summary`` is built on ``recall_vehicle_status``. A standard Athena view
resolves as the caller, so the hourly recall refresh (``recall_source.py`` reads all three
views) needs Glue ``GetTable`` on both base tables. Lake Formation is ADP's half and is
already held: the role has the engineering database and a table-wildcard grant from ADP
governance (``_CMS_SHARE_DATABASES``, stage D task 2.7b), read live 2026-10-20.

Properties:
  1. every engineering table the recall views read, its database and the catalog are
     reached by a Glue Allow on the FI role (any attachment path), matched as IAM globs,
     an intrinsic resource counted as ``*``;
  2. role-wide, every resource of an Allow whose actions can reach ``glue:`` and which can
     reach ``table/<engineering>/`` is one of the literal named-table ARNs in
     ``_ROLE_ENGINEERING_TABLES`` (no pattern, no unlisted table, no intrinsic), collected
     from the role's inline ``Policies``, ``AWS::IAM::Policy``/``ManagedPolicy`` (``Roles``)
     and ``AWS::IAM::RolePolicy`` (``RoleName``); a managed policy from outside the template
     other than Lambda logging, and NotAction/NotResource, are refused. On engineering the
     role's LF grant is a table wildcard (ADP governance), so this is the per-table gate.

Mutants (review g93 cycles 1-2): drop ``recall_campaigns_issued`` (1 fails); a ``recall_*`` or
``table/<eng>/*`` pattern in any statement, an unnamed GetTables grant, a CfnRolePolicy, an
unlisted literal table in another statement, ``glue:GetTableVersions`` on ``table/<eng>/*``
(2 fails).

Run from deployment/:
    .venv/bin/python -m pytest stacks/tests/test_ui_stack_fi_recall_engineering.py -v
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
_STACKS = _HERE.parent
_DEPLOYMENT = _STACKS.parent
for _d in (str(_DEPLOYMENT), str(_STACKS)):
    if _d not in sys.path:
        sys.path.insert(0, _d)

_STAGE = "staging"
_ACCOUNT = "123456789012"
_PRIMARY_REGION = "us-west-2"
_ADP_REGION = "us-east-1"
_UI_STACK = f"cms-{_STAGE}-ui"
_G = f"arn:aws:glue:{_ADP_REGION}:{_ACCOUNT}"
_ENG_DB = f"adp_{_STAGE}_engineering"

#: The engineering tables ADP 9.1's recall views read (ADP 9bb82e96, views/).
_RECALL_VIEW_ENGINEERING_TABLES = ("recall_campaigns_issued", "vehicle_build_components")

#: Every engineering table the FI role may hold Glue read on, role-wide (the maker track's
#: reads plus the recall views'). Literal on purpose, never imported from ui_stack; checked
#: equal to test_ui_stack_fi_maker.py's literal set below.
_ROLE_ENGINEERING_TABLES = frozenset({
    "fault_patterns", "quality_signals", "digital_thread", "vehicle_build_components",
    "fault_population_rates", "parameters", "recall_campaigns_issued",
})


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


_INTRINSIC = object()


def _resolve(node):
    """Join literal parts; any intrinsic other than Fn::Join/AWS::Partition becomes `*`.
    A Join whose parts aren't a literal list (an intrinsic list) is `*` too (fail closed)."""
    if isinstance(node, dict):
        if "Fn::Join" in node:
            sep, parts = node["Fn::Join"]
            if not isinstance(parts, list):
                return _INTRINSIC
            out = [_resolve(p) for p in parts]
            return sep.join("*" if o is _INTRINSIC else o for o in out)
        if node.get("Ref") == "AWS::Partition":
            return "aws"
        return _INTRINSIC
    return node


def _resources(stmt: dict) -> list[str]:
    raw = stmt.get("Resource", [])
    out = []
    for r in raw if isinstance(raw, list) else [raw]:
        v = _resolve(r)
        out.append("*" if v is _INTRINSIC else v)
    return out


def _actions(stmt: dict) -> list[str]:
    """Actions as strings; an intrinsic action is `*` (fail closed, review g93 c3 S1)."""
    raw = stmt.get("Action", [])
    out = []
    for a in raw if isinstance(raw, list) else [raw]:
        v = _resolve(a)
        out.append("*" if v is _INTRINSIC or not isinstance(v, str) else v)
    return out


def _covers_get_table(action: str) -> bool:
    a = action.lower()
    return a in ("*", "glue:*", "glue:gettable", "glue:get*")


def _reaches(resource: str, target: str) -> bool:
    pat = "^" + re.escape(resource).replace(r"\*", ".*").replace(r"\?", ".") + "$"
    return re.match(pat, target) is not None


def _fi_role_glue_allows(template: dict) -> list[dict]:
    return [s for s in _fi_role_statements(template)
            if s.get("Effect", "Allow") == "Allow" and any(map(_covers_get_table, _actions(s)))]


def _fi_role_statements(template: dict) -> list[dict]:
    """Every statement that can apply to the FI role: its inline ``Policies``, and every
    AWS::IAM::Policy / ManagedPolicy whose ``Roles``, or AWS::IAM::RolePolicy whose
    ``RoleName``, references it (review g93 c1 C1; the collector in
    test_ui_stack_fleet_intelligence_adp_grants.py does the same). Managed policies from
    outside the template can't be inspected, so only the Lambda logging one is allowed."""
    role_ids = [k for k, v in template["Resources"].items()
                if v["Type"] == "AWS::IAM::Role" and k.startswith("FleetIntelligenceRole")]
    assert len(role_ids) == 1, role_ids
    rid = role_ids[0]
    role = template["Resources"][rid]["Properties"]
    stmts: list[dict] = []
    for p in role.get("Policies", []):
        stmts.extend(p["PolicyDocument"]["Statement"])
    for v in template["Resources"].values():
        if v["Type"] not in ("AWS::IAM::Policy", "AWS::IAM::ManagedPolicy", "AWS::IAM::RolePolicy"):
            continue
        refs = json.dumps([v["Properties"].get("Roles", []), v["Properties"].get("RoleName")])
        if rid in refs:
            stmts.extend(v["Properties"]["PolicyDocument"]["Statement"])
    for m in role.get("ManagedPolicyArns", []):
        resolved = _resolve(m)
        assert isinstance(resolved, str) and resolved.endswith(
            ":iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"), (
            f"a managed policy from outside the template is attached to the FI role: {m}")
    return stmts


def _hits(template: dict, target: str) -> list[str]:
    return [str(s.get("Sid")) for s in _fi_role_glue_allows(template)
            if any(_reaches(r, target) for r in _resources(s))]


@pytest.mark.parametrize("table", _RECALL_VIEW_ENGINEERING_TABLES)
def test_recall_view_engineering_table_is_reached(ui_template, table) -> None:
    assert _hits(ui_template, f"{_G}:table/{_ENG_DB}/{table}"), (
        f"no Glue Allow on the FI role reaches {_ENG_DB}.{table}: the recall refresh's "
        "read of recall_campaigns_received / recall_vehicle_status fails once ADP 9.1's views apply"
    )


def test_recall_view_engineering_database_and_catalog_are_reached(ui_template) -> None:
    assert _hits(ui_template, f"{_G}:database/{_ENG_DB}")
    assert _hits(ui_template, f"{_G}:catalog")


def test_no_glue_allow_reaches_an_unnamed_engineering_table(ui_template) -> None:
    # A cheap probe, subsumed by test_engineering_tables_are_reached_by_name_only below.
    # Positive control first: the named table IS reached (the scan isn't vacuous).
    assert _hits(ui_template, f"{_G}:table/{_ENG_DB}/vehicle_build_components")
    assert _hits(ui_template, f"{_G}:table/{_ENG_DB}/some_future_table") == []



def _reaches_prefix(pattern: str, prefix: str) -> bool:
    """True when an IAM pattern (`*` any run, `?` one character) matches SOME string starting
    with `prefix` (copied from test_ui_stack_fi_maker.py; probe lists miss wildcards)."""
    seen, stack = set(), [(0, 0)]
    while stack:
        i, j = stack.pop()
        if j == len(prefix):
            return True
        if (i, j) in seen or i == len(pattern):
            continue
        seen.add((i, j))
        c = pattern[i]
        if c == "*":
            stack += [(i + 1, j), (i, j + 1)]
        elif c == "?" or c == prefix[j]:
            stack.append((i + 1, j + 1))
    return False


def test_engineering_tables_are_reached_by_name_only(ui_template) -> None:
    """Reviews g93 c1 C1 and c2 W1/W2: on the engineering database the role's Lake Formation
    grant is a table wildcard (ADP governance), so its Glue grants are the only per-table
    gate. Role-wide, every Allow whose actions can reach the Glue namespace (as IAM globs:
    `glue:Get*`, `glue:GetTableVersions`, `*` all count), from any attachment path, may reach
    `table/<engineering>/...` only through one of the literal ARNs for
    `_ROLE_ENGINEERING_TABLES`: a pattern, an unlisted table and an intrinsic (resolved to
    `*`) all fail; NotAction/NotResource is refused."""
    prefix = f"{_G}:table/{_ENG_DB}/"
    allowed = {prefix + t for t in _ROLE_ENGINEERING_TABLES}
    examined = 0
    for st in _fi_role_statements(ui_template):
        if st.get("Effect", "Allow") != "Allow":
            continue
        assert "NotAction" not in st and "NotResource" not in st, (
            f"an Allow with NotAction/NotResource can't be bounded: {st}")
        if not any(_reaches_prefix(a.lower(), "glue:") for a in _actions(st)):
            continue
        for r in _resources(st):
            # A policy variable in any segment (e.g. ${aws:PrincipalAccount}) can't be checked
            # against the synth's account/region prefix: refuse it (review g93 c3 S2).
            assert "${" not in r, (
                f"Sid={st.get('Sid')!r} uses a policy variable in a Glue resource: {r!r}")
            if _reaches_prefix(r, prefix):
                examined += 1
                assert r in allowed, (
                    f"Sid={st.get('Sid')!r} reaches an engineering table outside the named set: {r!r}")
    assert examined >= len(_ROLE_ENGINEERING_TABLES), (
        "anti-vacuity: the named engineering grants were not found")


def test_role_engineering_set_equals_the_maker_tests_literal_set() -> None:
    """The two literal lists of the role's engineering tables can't drift apart."""
    from stacks.tests import test_ui_stack_fi_maker as maker  # noqa: PLC0415

    assert set(maker._ENGINEERING_TABLES) == set(_ROLE_ENGINEERING_TABLES)
