"""Every method the commands Lambda handles under /api/geofences has an API Gateway route.

Issue: issues/2026-12-16-geofence-put-not-routed/ (prompt 376). The Lambda handled
`PUT /api/geofences/{geofenceId}` and the Fence editor sent it, but the stack had no PUT
method, so API Gateway refused every edit with 403 "Missing Authentication Token". Same
shape as F32 (routines route, spec 2026-09-02-cms-diagnostics-platform).

The Lambda side is read from `services/commands/commands_lambda.py` with `ast`: the
`if '/geofences' in path:` block's branches, each `method == '<M>'`, on the collection
(`/api/geofences`) or, when the branch tests `'/geofences/' in path`, the item resource
(`/api/geofences/{vehicleId}`). The two sets must be equal (OPTIONS is the CORS preflight)
and every route must use the same Cognito authorizer as the create route.

Run: cd deployment && .venv/bin/python -m pytest stacks/tests/test_commands_stack_geofence_routes.py -v
"""
from __future__ import annotations

import ast
import json
import os
import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
_REPO = _HERE.parent.parent.parent
for _dir in (str(_HERE.parent.parent), str(_HERE.parent)):
    if _dir not in sys.path:
        sys.path.insert(0, _dir)

_STAGE = "staging"
_ACCOUNT = "123456789012"
_REGION = "us-west-2"
_LAMBDA_SRC = _REPO / "services" / "commands" / "commands_lambda.py"
_COLLECTION = "/api/geofences"
_ITEM = "/api/geofences/{vehicleId}"


@pytest.fixture(scope="module")
def template() -> dict:
    try:
        from aws_cdk import App, Environment
        from stacks.commands_stack import CommandsStack
    except ImportError as exc:
        if os.environ.get("CI"):
            raise
        pytest.skip(f"aws_cdk unavailable: {exc}")
    old_stage = os.environ.get("DEPLOYMENT_STAGE")
    os.environ["DEPLOYMENT_STAGE"] = _STAGE
    try:
        app = App()
        CommandsStack(app, f"cms-{_STAGE}-commands", env=Environment(account=_ACCOUNT, region=_REGION))
        raw = app.synth().get_stack_by_name(f"cms-{_STAGE}-commands").template
    finally:
        if old_stage is None:
            os.environ.pop("DEPLOYMENT_STAGE", None)
        else:
            os.environ["DEPLOYMENT_STAGE"] = old_stage
    return json.loads(json.dumps(raw))


def _str_consts(node: ast.AST) -> set[str]:
    return {n.value for n in ast.walk(node) if isinstance(n, ast.Constant) and isinstance(n.value, str)}


def _method_compares(node: ast.AST) -> list[ast.Compare]:
    return [n for n in ast.walk(node)
            if isinstance(n, ast.Compare) and isinstance(n.left, ast.Name) and n.left.id == "method"
            and len(n.ops) == 1 and isinstance(n.ops[0], ast.Eq)
            and isinstance(n.comparators[0], ast.Constant)]


def lambda_geofence_routes(source: str) -> set[tuple[str, str]]:
    """(method, resource path) pairs the Lambda's `if '/geofences' in path:` block dispatches.

    Every `if`/`elif` anywhere in the block (inside try/with/else too) whose test compares
    `method == '<M>'` is a branch; it is on the item resource when its test also has
    `'/geofences/'`. A `method == ...` comparison outside any branch test fails the parse.
    """
    blocks = [n for n in ast.walk(ast.parse(source))
              if isinstance(n, ast.If) and isinstance(n.test, ast.Compare)
              and isinstance(n.test.left, ast.Constant) and n.test.left.value == "/geofences"
              and isinstance(n.test.ops[0], ast.In)]
    assert len(blocks) == 1, f"expected one `if '/geofences' in path:` block, found {len(blocks)}"
    routes, seen = set(), set()
    for stmt in ast.walk(blocks[0]):
        if stmt is blocks[0] or not isinstance(stmt, ast.If):
            continue
        compares = _method_compares(stmt.test)
        if not compares:
            continue
        methods = {c.comparators[0].value for c in compares}
        assert len(methods) == 1, f"branch at line {stmt.lineno} tests several methods: {methods}"
        seen.update(id(c) for c in compares)
        routes.add((methods.pop(), _ITEM if "/geofences/" in _str_consts(stmt.test) else _COLLECTION))
    stray = [c.lineno for c in _method_compares(blocks[0]) if id(c) not in seen]
    assert not stray, f"`method == ...` outside a branch test at lines {stray}: parser can't classify it"
    # Any other use of `method` (`in (...)`, `'X' == method`, `.upper()`, `match`) is a branch form
    # this parser can't read: fail rather than miss a route (review cycle 2 S5).
    classified = {id(c.left) for c in _method_compares(blocks[0]) if id(c) in seen}
    other = [n.lineno for n in ast.walk(blocks[0])
             if isinstance(n, ast.Name) and n.id == "method" and id(n) not in classified]
    assert not other, f"`method` used outside `method == '<M>'` at lines {other}: parser can't classify it"
    return routes


def _resource_paths(t: dict) -> dict[str, str]:
    res = {k: v for k, v in t["Resources"].items() if v["Type"] == "AWS::ApiGateway::Resource"}

    def path(lid: str) -> str:
        props = res[lid]["Properties"]
        parent = props["ParentId"]
        prefix = path(parent["Ref"]) if isinstance(parent, dict) and parent.get("Ref") in res else ""
        return f"{prefix}/{props['PathPart']}"

    return {lid: path(lid) for lid in res}


def gateway_routes(t: dict, prefix: str = _COLLECTION) -> dict[tuple[str, str], dict]:
    paths = _resource_paths(t)
    out = {}
    for v in t["Resources"].values():
        if v["Type"] != "AWS::ApiGateway::Method":
            continue
        p = v["Properties"]
        rid = p["ResourceId"]
        lid = rid.get("Ref") if isinstance(rid, dict) else None
        rpath = paths.get(lid)
        if rpath and (rpath == prefix or rpath.startswith(prefix + "/")) and p["HttpMethod"] != "OPTIONS":
            out[(p["HttpMethod"], rpath)] = p
    return out


def test_lambda_parser_sees_the_known_routes() -> None:
    routes = lambda_geofence_routes(_LAMBDA_SRC.read_text())
    assert {("POST", _COLLECTION), ("GET", _COLLECTION), ("GET", _ITEM), ("DELETE", _ITEM),
            ("PUT", _ITEM)} <= routes


def test_every_lambda_geofence_method_has_a_gateway_route(template: dict) -> None:
    want = lambda_geofence_routes(_LAMBDA_SRC.read_text())
    have = set(gateway_routes(template))
    assert want - have == set(), f"Lambda handles these with no API Gateway route: {sorted(want - have)}"
    assert have - want == set(), f"API Gateway routes the Lambda doesn't handle: {sorted(have - want)}"


def test_put_route_exists(template: dict) -> None:
    assert ("PUT", _ITEM) in gateway_routes(template)


def test_every_geofence_route_uses_the_create_routes_authorizer(template: dict) -> None:
    routes = gateway_routes(template)
    create = routes[("POST", _COLLECTION)]
    assert create["AuthorizationType"] == "COGNITO_USER_POOLS"
    for key, p in routes.items():
        assert p["AuthorizationType"] == "COGNITO_USER_POOLS", key
        assert p["AuthorizerId"] == create["AuthorizerId"], key
        assert p["Integration"] == create["Integration"], key


@pytest.mark.parametrize("drop", ["PUT", "DELETE"])
def test_dropping_a_method_is_caught(template: dict, drop: str) -> None:
    """The equality check names a missing item route (checks the comparison, not the stack;
    the stack mutants are in issues/2026-12-16-geofence-put-not-routed/decisions.md)."""
    want = lambda_geofence_routes(_LAMBDA_SRC.read_text())
    have = {k for k in gateway_routes(template) if k != (drop, _ITEM)}
    assert want - have == {(drop, _ITEM)}


_PARSER_SRC = '''
def handler(event, context):
    if '/geofences' in path:
        if method == 'GET' and path.endswith('/geofences'):
            pass
        elif method == 'PATCH' and '/geofences/' in path:
            pass
        else:
            try:
                if method == 'PUT' and '/geofences/' in path:
                    pass
            finally:
                pass
        with ctx:
            if method == 'POST' and path.endswith('/geofences'):
                pass
'''


def test_parser_finds_elif_try_and_with_branches() -> None:
    assert lambda_geofence_routes(_PARSER_SRC) == {
        ("GET", _COLLECTION), ("PATCH", _ITEM), ("PUT", _ITEM), ("POST", _COLLECTION)}


def test_parser_refuses_a_method_compare_it_cannot_classify() -> None:
    src = _PARSER_SRC + "        ok = method == 'HEAD'\n"
    with pytest.raises(AssertionError, match="outside a branch test"):
        lambda_geofence_routes(src)


@pytest.mark.parametrize("branch", [
    "if method in ('PATCH',) and '/geofences/' in path:",
    "if 'PATCH' == method and '/geofences/' in path:",
    "if method.upper() == 'PATCH' and '/geofences/' in path:",
])
def test_parser_refuses_branch_forms_it_cannot_read(branch: str) -> None:
    src = _PARSER_SRC + f"        {branch}\n            pass\n"
    with pytest.raises(AssertionError, match="can't classify"):
        lambda_geofence_routes(src)
