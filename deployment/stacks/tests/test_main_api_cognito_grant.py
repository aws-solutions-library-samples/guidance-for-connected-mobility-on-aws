# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""main_api's Cognito grant is exactly what its code calls, per user pool
(issue 2026-11-03-main-api-cognito-write-scope).

main_api's role holds Cognito user-admin writes because the admin User Management
page (`/api/v1/users*`) and the Driver Account panel (`/api/v1/driver-users*`) run in
the same Lambda as every read route, including the Action Queue's `ListUsers` for
decider names. IAM has no condition key that separates those routes, so the grant
can't be narrower than the set of actions the code calls. This guard keeps it at
exactly that set:

- an action granted that no main_api code calls fails (least privilege);
- an action the code calls on a pool that the grant lacks fails here, not as
  AccessDenied on a User Management action in staging;
- a Cognito action on any resource other than the pools the Lambda's
  `USER_POOL_ID` / `VSA_USER_POOL_ID` name (e.g. `userpool/*`) fails;
- wildcard actions (`cognito-idp:*`, `cognito-idp:Admin*`, `*`) count as every
  operation they match, wherever the statement lives (role inline policies,
  `AWS::IAM::Policy`, `AWS::IAM::RolePolicy`, managed policies); any other resource
  that attaches a policy document to the role fails as unreadable.

It reads the synthesized template only. A policy attached to the live role by hand
is invisible to it (`CmsDeviceFarmViewer` is one; it held no Cognito action when
read on 2026-11-03).

The call map comes from main_api's non-test modules: every call to a method named
like a `cognito-idp` operation (botocore's service model) must be classified, by its
`UserPoolId=` variable (`_POOL_VARS`), as a known non-Cognito call
(`_NOT_COGNITO`), or as an operation botocore marks `noAuth` (no IAM check, e.g.
`InitiateAuth`). Each `_POOL_VARS` variable is followed through assignments and
function parameters, defaults and callers included (`_check_pool_vars`). These fail
as unclassified, so they need a decision here: a new Cognito call; such a method
passed without being called (`executor.submit(client.admin_x, ...)`); a string literal
equal to an operation's method or API name; `getattr`, `get_paginator`, `get_waiter`,
`_make_api_call`, `attrgetter` or `methodcaller` with a non-constant name; `getattr`
referenced without a call. A reviewed exception goes in `_DYNAMIC_OK`.

The stack is synthesized twice: with `vsaUserPoolId` set (two pools, so the
per-pool split is checked) and without it (staging's single pool).

Synthetic identifiers only: the AWS-documentation account placeholder.

Run (from deployment/):
    .venv/bin/python -m pytest stacks/tests/test_main_api_cognito_grant.py -v
"""
from __future__ import annotations

import ast
import fnmatch
import json
import os
import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
_DEPLOYMENT = _HERE.parent.parent
_MAIN_API = _DEPLOYMENT.parent / "modules/cms_ui/source/handlers/main_api"
for _dir in (str(_DEPLOYMENT), str(_HERE.parent)):
    if _dir not in sys.path:
        sys.path.insert(0, _dir)

_STAGE = "staging"
_ACCOUNT = "123456789012"
_REGION = "us-west-2"
_UI_STACK = f"cms-{_STAGE}-ui"
_VSA_POOL = f"{_REGION}_VsaTestPool"
_POOL_ARN_PREFIX = f"arn:aws:cognito-idp:{_REGION}:{_ACCOUNT}:userpool/"

if not (_DEPLOYMENT.parent / "modules/cms_ui/source/frontend/build").is_dir():
    pytest.skip("synth needs modules/cms_ui/source/frontend/build (yarn build)", allow_module_level=True)

# (file relative to main_api, variable passed as UserPoolId=) -> the env var it holds.
# `_check_pool_vars` follows each variable through its assignments and, where it is a
# function parameter, through every call to that function.
_POOL_VARS = {
    ("index.py", "user_pool_id"): "USER_POOL_ID",
    ("index.py", "vsa_pool_id"): "VSA_USER_POOL_ID",
    ("fi_action_queue.py", "user_pool_id"): "USER_POOL_ID",
}

# (file, method, receiver source) calls whose name matches a Cognito operation but
# whose client is another service. Each must still be found (stale entries fail).
_NOT_COGNITO = {
    ("vehicle_cert_store.py", "tag_resource", "sm"),  # Secrets Manager TagResource
}

# (file, source text) of a reviewed string literal or dynamic lookup (`getattr(obj, x)`)
# that the call-map scan flags but that can't reach a Cognito client. Empty today.
_DYNAMIC_OK: set = set()

# AWS-managed policies the role may carry; none grants a cognito-idp action. A new one
# must be checked for Cognito actions before it is added here.
_AWS_MANAGED_OK = {
    "service-role/AWSLambdaBasicExecutionRole",
    "service-role/AWSLambdaVPCAccessExecutionRole",
}


def _cognito_model():
    import botocore.session  # noqa: PLC0415
    from botocore import xform_name  # noqa: PLC0415

    model = botocore.session.get_session().get_service_model("cognito-idp")
    ops = {xform_name(o): o for o in model.operation_names}
    no_auth = {o for o in model.operation_names
               if model.operation_model(o).auth_type == "none"
               or "smithy.api#noAuth" in (getattr(model.operation_model(o), "auth", None) or [])}
    return ops, no_auth


def _main_api_files():
    files = []
    for root, dirs, names in os.walk(_MAIN_API):
        dirs[:] = sorted(d for d in dirs if d not in ("tests", "__pycache__"))
        for name in sorted(names):
            if name.endswith(".py") and not name.startswith("test_") and name != "conftest.py":
                files.append(Path(root) / name)
    assert len(files) > 10, files
    return files


_DYNAMIC_CALLS = {"_make_api_call", "get_paginator", "get_waiter", "attrgetter", "methodcaller"}


def _call_map():
    """({env var: {IAM action}}, [no-IAM ops called], {_NOT_COGNITO entries seen})."""
    _check_pool_vars()
    ops, no_auth = _cognito_model()
    op_strings = set(ops) | set(ops.values())  # method names and API names
    called: dict = {}
    no_iam, not_cognito_seen, unclassified = [], set(), []
    for path in _main_api_files():
        rel = path.relative_to(_MAIN_API).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"))
        calls_by_func = {id(n.func): n for n in ast.walk(tree) if isinstance(n, ast.Call)}

        def flag(node, why):
            if (rel, ast.unparse(node)) not in _DYNAMIC_OK:
                unclassified.append(f"{rel}:{node.lineno} {why}")

        for node in ast.walk(tree):
            # A string naming an operation could reach a client through getattr(),
            # get_paginator(), methodcaller() or _make_api_call().
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value in op_strings:
                flag(node, f"string {node.value!r} (dynamic call?)")
                continue
            # getattr itself passed around or rebound (g = getattr) escapes the rule below.
            if isinstance(node, ast.Name) and node.id == "getattr" and id(node) not in calls_by_func:
                flag(node, "getattr referenced without a call")
                continue
            # Dynamic dispatch whose target this scan can't read.
            if isinstance(node, ast.Call):
                f = node.func
                name = f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else None
                dynamic = (name == "getattr" and len(node.args) >= 2
                           and not isinstance(node.args[1], ast.Constant)) or (
                    name in _DYNAMIC_CALLS and not (node.args and isinstance(node.args[0], ast.Constant)))
                if dynamic:
                    flag(node, f"{ast.unparse(f)}(<non-constant name>)")
                continue
            if not (isinstance(node, ast.Attribute) and node.attr in ops):
                continue
            key = (rel, node.attr, ast.unparse(node.value))
            if key in _NOT_COGNITO:
                not_cognito_seen.add(key)
                continue
            where = f"{rel}:{node.lineno} {node.attr}"
            if id(node) not in calls_by_func:
                # Passed uncalled: executor.submit(), functools.partial(), a retry helper.
                unclassified.append(f"{where} (method reference, not called here)")
                continue
            node = calls_by_func[id(node)]
            op = ops[node.func.attr]
            if op in no_auth:
                no_iam.append(op)
                continue
            pool_kw = [k.value for k in node.keywords if k.arg == "UserPoolId"]
            var = pool_kw[0].id if len(pool_kw) == 1 and isinstance(pool_kw[0], ast.Name) else None
            env = _POOL_VARS.get((rel, var))
            if env is None:
                unclassified.append(f"{where} (UserPoolId={ast.unparse(pool_kw[0]) if pool_kw else 'missing'})")
                continue
            called.setdefault(env, set()).add(op)
    assert not unclassified, (
        f"main_api calls Cognito operation(s) this guard can't place on a pool: {unclassified}. "
        "Pass UserPoolId= a variable listed in _POOL_VARS; list a non-Cognito client call in "
        "_NOT_COGNITO; or, for a reviewed string or dynamic lookup that can't reach a Cognito "
        "client, add (file, source text) to _DYNAMIC_OK")
    return called, no_iam, not_cognito_seen


def _parents(tree) -> dict:
    return {id(c): n for n in ast.walk(tree) for c in ast.iter_child_nodes(n)}


def _pool_consts(expr, rel) -> set:
    """Pool env vars an expression can read: env-name strings, and _POOL_VARS names in `rel`."""
    envs = set(_POOL_VARS.values())
    out = {c.value for c in ast.walk(expr) if isinstance(c, ast.Constant) and c.value in envs}
    return out | {_POOL_VARS[(rel, n.id)] for n in ast.walk(expr)
                  if isinstance(n, ast.Name) and (rel, n.id) in _POOL_VARS}


def _check_pool_vars():
    """Each _POOL_VARS variable holds only its own env var's pool id, however it is bound.

    An assignment must read only that env var. A function parameter of that name is
    checked at every call to the function in main_api (by keyword or position, and
    through `from m import f`; an aliased import fails): the argument must read only
    that env var or a _POOL_VARS variable for it. A default must be a literal or read
    only that env var. Any other binding (tuple unpack, for/with/except target, walrus,
    match capture, import, global, method or lambda parameter) fails, because this
    guard can't follow it.
    """
    trees = {p.relative_to(_MAIN_API).as_posix(): ast.parse(p.read_text(encoding="utf-8"))
             for p in _main_api_files()}
    for (rel, var), env in _POOL_VARS.items():
        tree = trees[rel]
        parent = _parents(tree)
        bound = 0
        for n in ast.walk(tree):
            where = f"{rel}:{getattr(n, 'lineno', '?')} {var}"
            if isinstance(n, ast.Name) and n.id == var and not isinstance(n.ctx, ast.Load):
                p = parent[id(n)]
                direct = (isinstance(p, ast.Assign) and any(t is n for t in p.targets)) or (
                    isinstance(p, (ast.AnnAssign, ast.AugAssign)) and p.target is n)
                assert direct and p.value is not None, (
                    f"{where}: bound by a {type(p).__name__}, which this guard can't follow")
                assert _pool_consts(p.value, rel) == {env}, (
                    f"{where} reads {sorted(_pool_consts(p.value, rel))}, expected only {env}")
                bound += 1
            elif isinstance(n, ast.arg) and n.arg == var:
                fn = parent[id(parent[id(n)])]  # arg -> arguments -> def
                assert isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)), (
                    f"{where}: parameter of a {type(fn).__name__}")
                assert not isinstance(parent.get(id(fn)), ast.ClassDef), (
                    f"{where}: method parameter (argument positions shift); not supported")
                _check_param_callers(fn, rel, var, env, trees)
                bound += 1
            elif (isinstance(n, ast.ExceptHandler) and n.name == var) or (
                    isinstance(n, (ast.Global, ast.Nonlocal)) and var in n.names) or (
                    isinstance(n, (ast.Import, ast.ImportFrom))
                    and any((a.asname or a.name) == var for a in n.names)) or (
                    isinstance(n, (ast.MatchAs, ast.MatchStar)) and n.name == var) or (
                    isinstance(n, ast.MatchMapping) and n.rest == var):
                raise AssertionError(f"{where}: bound by a {type(n).__name__}, which this guard can't follow")
        assert bound, f"{rel}: {var} is never bound"


def _check_param_callers(fn, fn_rel, var, env, trees):
    """Every call to `fn` in main_api passes `var` from the `env` pool (or omits it)."""
    a = fn.args
    positional = [x.arg for x in a.posonlyargs + a.args]
    if var in positional:
        idx = positional.index(var)
        first_default = len(positional) - len(a.defaults)
        default = a.defaults[idx - first_default] if idx >= first_default else None
    else:
        idx = None
        default = a.kw_defaults[[x.arg for x in a.kwonlyargs].index(var)]
    if default is not None:
        literal = isinstance(default, ast.Constant) and default.value not in set(_POOL_VARS.values())
        assert literal or _pool_consts(default, fn_rel) == {env}, (
            f"{fn_rel}:{fn.lineno} {fn.name}({var}={ast.unparse(default)}): a default must be a "
            f"literal or read only {env}")
    for rel, tree in trees.items():
        call_funcs = {id(c.func): c for c in ast.walk(tree) if isinstance(c, ast.Call)}
        for n in ast.walk(tree):
            if isinstance(n, ast.ImportFrom):
                for alias in n.names:
                    assert not (alias.name == fn.name and alias.asname not in (None, fn.name)), (
                        f"{rel}:{n.lineno} imports {fn.name} as {alias.asname}; import it by its own "
                        f"name so this guard can check the {var} its callers pass")
                continue
            named = (isinstance(n, ast.Name) and n.id == fn.name) or (
                isinstance(n, ast.Attribute) and n.attr == fn.name)
            if not named:
                continue
            where = f"{rel}:{n.lineno} {fn.name}"
            assert id(n) in call_funcs, f"{where}: referenced without a call, so its {var} can't be checked"
            c = call_funcs[id(n)]
            assert not any(isinstance(x, ast.Starred) for x in c.args) and all(k.arg for k in c.keywords), (
                f"{where}: *args/**kwargs may carry {var}; pass it by name")
            kw = [k.value for k in c.keywords if k.arg == var]
            expr = kw[0] if kw else (c.args[idx] if idx is not None and idx < len(c.args) else None)
            if expr is None:
                continue  # the default, checked above
            assert _pool_consts(expr, rel) == {env}, (
                f"{where} passes {var}={ast.unparse(expr)}, which isn't only the {env} pool")


def _synth(context: dict) -> dict:
    from aws_cdk import App, Environment  # noqa: PLC0415
    from stacks.ui_stack import UIStack  # noqa: PLC0415

    overrides = {"DEPLOYMENT_STAGE": _STAGE, "DRIVER_SELF_GUARD_ENABLED": "true"}
    saved = {k: os.environ.get(k) for k in overrides}
    os.environ.update(overrides)
    try:
        app = App(context=context)
        UIStack(app, _UI_STACK, env=Environment(account=_ACCOUNT, region=_REGION))
        return json.loads(json.dumps(app.synth().get_stack_by_name(_UI_STACK).template))
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _as_list(v):
    return v if isinstance(v, list) else [v]


def _main_api(template: dict):
    """(env, statements, AWS-managed policy names) for main_api's role."""
    fns = [r["Properties"] for r in template["Resources"].values()
           if r.get("Type") == "AWS::Lambda::Function"
           and r["Properties"].get("Handler") == "index.handler"
           and "FLEET_ENROLLMENT_TABLE_NAME" in ((r["Properties"].get("Environment") or {}).get("Variables") or {})]
    assert len(fns) == 1, f"expected one main_api Lambda, found {len(fns)}"
    fn = fns[0]
    role_id = fn["Role"]["Fn::GetAtt"][0]
    role = template["Resources"][role_id]["Properties"]
    statements = []
    for p in role.get("Policies") or []:
        statements += [dict(s, _policy=p["PolicyName"]) for s in p["PolicyDocument"]["Statement"]]
    managed_refs, aws_managed = set(), set()
    for m in role.get("ManagedPolicyArns") or []:
        if isinstance(m, dict) and "Ref" in m:
            managed_refs.add(m["Ref"])
            continue
        text = m if isinstance(m, str) else "".join(
            p if isinstance(p, str) else "aws" for p in m["Fn::Join"][1])
        assert ":iam::aws:policy/" in text, f"unrecognised managed policy ARN {m}"
        aws_managed.add(text.split(":iam::aws:policy/", 1)[1])
    for rid, r in template["Resources"].items():
        props = r.get("Properties", {})
        rtype = r.get("Type")
        if rtype == "AWS::IAM::Policy" and {"Ref": role_id} in props.get("Roles", []):
            statements += [dict(s, _policy=f"attached:{rid}") for s in props["PolicyDocument"]["Statement"]]
        elif rtype == "AWS::IAM::ManagedPolicy" and (
                rid in managed_refs or {"Ref": role_id} in props.get("Roles", [])):
            statements += [dict(s, _policy=f"managed:{rid}") for s in props["PolicyDocument"]["Statement"]]
        elif rtype == "AWS::IAM::RolePolicy" and props.get("RoleName") == {"Ref": role_id}:
            statements += [dict(s, _policy=f"role-policy:{rid}") for s in props["PolicyDocument"]["Statement"]]
        elif rid != role_id and "PolicyDocument" in props and any(
                ref in json.dumps({k: v for k, v in props.items() if k != "PolicyDocument"})
                for ref in (f'"{role_id}"', "${" + role_id + "}", "${" + role_id + ".")):
            # Attaches a policy to the role in a shape this reader doesn't parse.
            raise AssertionError(f"{rid} ({rtype}) carries a policy for main_api's role in a shape this guard can't read")
    return fn["Environment"]["Variables"], statements, aws_managed


def _pool_of_env(value) -> tuple:
    """A pool key for a Lambda env value: ('ref', logical id) or ('id', literal pool id)."""
    if isinstance(value, dict) and set(value) == {"Ref"}:
        return ("ref", value["Ref"])
    assert isinstance(value, str) and value and "*" not in value, f"unexpected pool id value {value!r}"
    return ("id", value)


def _pool_of_resource(res) -> tuple:
    """A pool key for a policy Resource, or ('other', text) for anything else."""
    if isinstance(res, dict) and "Fn::GetAtt" in res and res["Fn::GetAtt"][1] == "Arn":
        return ("ref", res["Fn::GetAtt"][0])
    if isinstance(res, dict) and "Fn::Join" in res:
        sep, parts = res["Fn::Join"]
        lits = ["aws" if p == {"Ref": "AWS::Partition"} else p for p in parts]
        if (sep == "" and len(lits) == 2 and lits[0] == _POOL_ARN_PREFIX
                and isinstance(lits[1], dict) and set(lits[1]) == {"Ref"}):
            return ("ref", lits[1]["Ref"])
        if all(isinstance(p, str) for p in lits):
            res = sep.join(lits)
    if isinstance(res, str) and res.startswith(_POOL_ARN_PREFIX):
        pool = res[len(_POOL_ARN_PREFIX):]
        if pool and not any(c in pool for c in "*?/"):
            return ("id", pool)
    return ("other", json.dumps(res))


def _granted(statements) -> dict:
    """{pool key: {IAM action}} granted by Allow statements, wildcards expanded."""
    ops, _ = _cognito_model()
    names = sorted(ops.values())
    granted: dict = {}
    for s in statements:
        if s.get("Effect") != "Allow":
            continue
        # A statement this guard can't read as an action/resource list would hide a grant.
        assert "NotAction" not in s and "NotResource" not in s, s
        patterns = [a.lower() for a in _as_list(s["Action"])]
        for p in patterns:
            # An action newer than the installed botocore model would otherwise be skipped.
            assert not p.startswith("cognito-idp:") or any(
                fnmatch.fnmatchcase(f"cognito-idp:{n}".lower(), p) for n in names), (
                f"{s['_policy']}: {p} matches no cognito-idp operation in this botocore; upgrade it")
        actions = {n for n in names if any(fnmatch.fnmatchcase(f"cognito-idp:{n}".lower(), p)
                                           for p in patterns)}
        if not actions:
            continue
        assert "Condition" not in s, f"{s['_policy']}: Cognito statement with a condition this guard can't read: {s}"
        for res in _as_list(s["Resource"]):
            pool = _pool_of_resource(res)
            assert pool[0] != "other", (
                f"{s['_policy']}: Cognito actions {sorted(actions)} on a resource that isn't a "
                f"single user pool: {pool[1]}")
            granted.setdefault(pool, set()).update(actions)
    return granted


def _called_by_pool(env: dict) -> dict:
    called, _, _ = _call_map()
    by_pool: dict = {}
    for var, actions in called.items():
        assert var in env, f"main_api reads {var} but the Lambda doesn't set it"
        by_pool.setdefault(_pool_of_env(env[var]), set()).update(actions)
    return by_pool


@pytest.fixture(scope="module")
def two_pools():
    return _main_api(_synth({"vsaUserPoolId": _VSA_POOL}))


@pytest.fixture(scope="module")
def one_pool():
    return _main_api(_synth({}))


def test_call_map_is_not_vacuous():
    called, no_iam, not_cognito_seen = _call_map()  # runs _check_pool_vars first
    assert set(called) == {"USER_POOL_ID", "VSA_USER_POOL_ID"}, sorted(called)
    # Spot checks: the Action Queue read, one User Management write, a driver-pool read.
    for env, action in (("USER_POOL_ID", "ListUsers"), ("USER_POOL_ID", "AdminSetUserPassword"),
                        ("USER_POOL_ID", "AdminDeleteUser"), ("VSA_USER_POOL_ID", "AdminGetUser")):
        assert action in called[env], (env, action, sorted(called[env]))
    assert sum(len(a) for a in called.values()) >= 15, called
    assert "InitiateAuth" in no_iam, no_iam  # connected_services_proxy; keyed on ClientId
    assert not_cognito_seen == _NOT_COGNITO, f"stale _NOT_COGNITO entries: {_NOT_COGNITO - not_cognito_seen}"


def test_lambda_names_two_distinct_pools_when_vsa_pool_is_set(two_pools):
    env, _, _ = two_pools
    assert _pool_of_env(env["USER_POOL_ID"])[0] == "ref"
    assert _pool_of_env(env["VSA_USER_POOL_ID"]) == ("id", _VSA_POOL)


def test_single_pool_lambda_names_the_same_pool_twice(one_pool):
    env, _, _ = one_pool
    assert _pool_of_env(env["USER_POOL_ID"])[0] == "ref"
    assert _pool_of_env(env["VSA_USER_POOL_ID"]) == _pool_of_env(env["USER_POOL_ID"])


@pytest.mark.parametrize("synth_name", ["two_pools", "one_pool"])
def test_cognito_grant_is_exactly_what_main_api_calls_per_pool(synth_name, request):
    env, statements, _ = request.getfixturevalue(synth_name)
    want = _called_by_pool(env)
    got = _granted(statements)
    assert got, "no Cognito grant found on main_api's role"
    assert set(got) == set(want), f"pools granted {sorted(got)} vs pools called {sorted(want)}"
    for pool in want:
        assert got[pool] == want[pool], (
            f"{pool}: granted but never called: {sorted(got[pool] - want[pool])}; "
            f"called but not granted: {sorted(want[pool] - got[pool])}")


def test_no_aws_managed_policy_outside_the_known_set(one_pool):
    _, _, aws_managed = one_pool
    assert aws_managed <= _AWS_MANAGED_OK, sorted(aws_managed - _AWS_MANAGED_OK)
