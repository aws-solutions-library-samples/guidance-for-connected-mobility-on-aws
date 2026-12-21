#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Live verification that ``scope=adp`` has been removed from the Fleet
Intelligence lifecycle route.

Spec: ADP ``.kiro/specs/2026-09-30-cms-adp-convergence-stage1`` § F, task 7.3.

**Not collected by pytest** — this file is an operator script. Run it directly:

    LIVE_TESTS=1 python3 services/fleet_intelligence/tests/live_verify_scope_removed.py

What it does
------------
Dry run (default):
    Reads stack outputs ``cms-staging-ui`` (``APIEndpoint``, ``UserPoolId``),
    lists the pool's app clients to find the one that allows USER_PASSWORD_AUTH,
    and prints the plan. No writes.

--apply (requires LIVE_TESTS=1):
    Creates two ephemeral Cognito users:
      * ``livetest-fi-scope-admin-…@example.invalid``   (group: platform-admin)
      * ``livetest-fi-scope-op-…@example.invalid``      (group: fleet-operator;
        custom:fleetIds = the four stage-1 demo fleet slugs, comma-separated)
    Calls ``GET /api/v1/fleet-intelligence/lifecycle`` ten times:
      * portal-wide without scope=adp (platform-admin)
      * portal-wide with scope=adp (must equal the first, apart from timestamps)
      * per each of the four fleet slugs, with and without scope=adp
        (fleet-operator user; 8 calls total across the four slugs)
    Checks every response meets the acceptance criteria. Deletes the two users
    in ``finally`` (also wired to SIGTERM).

Checks
------
1. Every call returns HTTP 200.
2. Portal-wide: body with ``scope=adp`` ≡ body without, except ``computedAt``
   and ``checkedAt`` fields.
3. Per fleet slug: distinct vehicleIds in ``rows`` > 0 and ≤ the manifest
   count; every row's ``fleetId`` equals the slug.
4. ``population`` is non-null, contains no per-vehicle key and no VIN-shaped
   token, and is equal for both the admin and the fleet-operator user.
5. Portal-wide (platform-admin) rows include every demo fleet.
6. The CMS ``vehicles`` count per slug (``fleetId`` scan) equals the manifest
   count (rental 3000, delivery 800, field 300, city 150).

Guard
-----
``--account-id`` is required; the STS caller account must match before any other
call, in dry run too. In dry-run mode ``readonly_guard.install_process_guard()``
refuses every boto3 write in the process. In both modes every client is built
from a session carrying ``install_guard``: it admits reads and, only under
``--apply``, the Cognito calls this run makes for the usernames it generated
(AdminCreateUser, AdminSetUserPassword, AdminAddUserToGroup with
platform-admin/fleet-operator, AdminDeleteUser, InitiateAuth USER_PASSWORD_AUTH).

Exit codes: 0 pass, 1 fail, 2 skipped/refused.
"""
from __future__ import annotations

import argparse
import base64
import contextlib
import json
import math
import os
import re
import secrets
import signal
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# Import readonly_guard from the scripts directory.
# ---------------------------------------------------------------------------
_SCRIPTS = Path(__file__).resolve().parents[3] / "deployment" / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))
import readonly_guard  # noqa: E402

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
_LIFECYCLE_PATH = "/api/v1/fleet-intelligence/lifecycle"
_STAGE = "staging"
_REGION = "us-west-2"

# The four demo fleet slugs and their expected vehicle counts (spec § D9).
_FLEET_SLUGS: dict[str, int] = {
    "demo-rental-carshare":   3_000,
    "demo-lastmile-delivery":   800,
    "demo-field-service":       300,
    "demo-city-public":         150,
}

# Timestamp keys excluded from body-equality checks (they differ by call time).
_TIMESTAMP_KEYS: frozenset[str] = frozenset({"computedAt", "checkedAt"})

# VIN pattern: ISO 3779 — 17 chars, no I/O/Q, as a whole token.
_VIN_RE = re.compile(r"(?<![A-Z0-9])[A-HJ-NPR-Z0-9]{17}(?![A-Z0-9])")

# Per-vehicle keys that must never appear in the population block.
# Exact-match normalized keys (strip _ and -)
_PER_VEHICLE_EXACT: frozenset[str] = frozenset({
    "vin", "vins", "series", "topcrossovers", "name", "sub",
})
# Substring fragments — any normalized key containing one of these is refused
_PER_VEHICLE_PARTS: tuple[str, ...] = (
    "vehicleid", "fleetid", "owner", "driver",
    "email", "phone", "thing", "device", "customer", "address", "plate",
    "userid", "username", "cognito",
)


# ---------------------------------------------------------------------------
# Utility functions (also unit-tested by test_live_verify_scope_removed.py)
# ---------------------------------------------------------------------------

def _strip_timestamps(obj: Any) -> Any:
    """Return a deep copy of *obj* with all ``_TIMESTAMP_KEYS`` removed."""
    if isinstance(obj, dict):
        return {k: _strip_timestamps(v) for k, v in obj.items() if k not in _TIMESTAMP_KEYS}
    if isinstance(obj, list):
        return [_strip_timestamps(v) for v in obj]
    return obj


def _normalize_body(obj: Any) -> Any:
    """Strip timestamps and sort ``rows`` by ``vehicleId`` for stable comparison.

    Row ordering in the lifecycle cache is non-deterministic across Athena
    refreshes.  Sorting by ``vehicleId`` before comparison eliminates false
    parity failures when two calls straddle a cache refresh that only reorders
    identical data.
    """
    if isinstance(obj, dict):
        result = {}
        for k, v in obj.items():
            if k in _TIMESTAMP_KEYS:
                continue
            if k == "rows" and isinstance(v, list):
                result[k] = sorted(
                    [_normalize_body(r) for r in v],
                    key=lambda r: (r.get("vehicleId") or ""),
                )
            else:
                result[k] = _normalize_body(v)
        return result
    if isinstance(obj, list):
        return [_normalize_body(v) for v in obj]
    return obj


def _close(a: Any, b: Any) -> bool:
    """Structural equality; floats within a relative 1e-9 (FI sums some floats in row order,
    so a refresh that only reorders rows can move the last bits)."""
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(_close(a[k], b[k]) for k in a)
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(_close(x, y) for x, y in zip(a, b))
    if isinstance(a, float) or isinstance(b, float):
        return (isinstance(a, (int, float)) and isinstance(b, (int, float))
                and not isinstance(a, bool) and not isinstance(b, bool)
                and math.isclose(a, b, rel_tol=1e-9, abs_tol=1e-12))
    return a == b


def first_difference(a: dict, b: dict) -> str:
    """The first top-level key whose normalised values differ, for the FAIL detail."""
    na, nb = _normalize_body(a), _normalize_body(b)
    for k in sorted(set(na) | set(nb)):
        if not _close(na.get(k), nb.get(k)):
            return k
    return "(none)"


def bodies_equal_except_computed(a: dict, b: dict) -> bool:
    """True iff bodies *a* and *b* are equal after stripping timestamps and
    normalising ``rows`` order by ``vehicleId``.

    The lifecycle endpoint may emit different ``computedAt``/``checkedAt`` values
    on successive calls (cache refresh races, etc.).  Rows may also be reordered
    when the cache is rebuilt.  Any other difference is a real mismatch.
    """
    return _close(_normalize_body(a), _normalize_body(b))


def _snapshot(body: Any) -> tuple:
    """The cache snapshot a body was built from: its own and its population's computedAt."""
    if not isinstance(body, dict):
        return (None, None)
    return body.get("computedAt"), (body.get("population") or {}).get("computedAt")


def _parity_pair(
    cms: Any,
    path: str,
    tok: str,
    q1: "dict | None",
    q2: "dict | None",
    *,
    max_retries: int = 3,
) -> "tuple[int, dict, int, dict, bool]":
    """Fetch two responses; retry when their top-level ``computedAt`` values differ.

    The lifecycle cache can refresh between the two calls of a parity pair,
    reordering ``rows`` and bumping ``computedAt``.  A same-snapshot pair has
    matching ``computedAt``; re-fetching finds one within the cache TTL.

    Returns ``(s1, b1, s2, b2, snapshot_moved)`` where *snapshot_moved* is
    True if no same-snapshot pair was found within *max_retries* attempts.
    """
    last: "tuple[int, dict, int, dict]" = (200, {}, 200, {})
    for _ in range(max_retries):
        s1, b1 = cms.get(path, tok, q1)
        s2, b2 = cms.get(path, tok, q2)
        last = (s1, b1, s2, b2)
        if _snapshot(b1) == _snapshot(b2):
            return s1, b1, s2, b2, False
    s1, b1, s2, b2 = last
    return s1, b1, s2, b2, True


def population_ok(pop: Any) -> tuple[bool, str]:
    """Return ``(True, "")`` if *pop* contains no per-vehicle key and no VIN.

    Returns ``(False, reason)`` on the first violation found.
    """
    if pop is None:
        return False, "population is None"
    # VIN-shaped tokens in string values and in keys (whole-token match, not substring).
    for v in list(_all_string_values(pop)) + sorted(_all_keys(pop)):
        m = _VIN_RE.search(v.upper())
        if m:
            return False, f"VIN-shaped token in population: {m.group()[:8]}…"
    # Check for per-vehicle keys at any depth.
    lowered = {k.replace("_", "").replace("-", "").lower() for k in _all_keys(pop)}
    for key in lowered:
        if key in _PER_VEHICLE_EXACT:
            return False, f"per-vehicle key {key!r} found in population"
        for part in _PER_VEHICLE_PARTS:
            if part in key:
                return False, f"per-vehicle key pattern {part!r} found in population"
    return True, ""


def _all_keys(obj: Any) -> set[str]:
    """Recursively collect all dict keys in *obj*."""
    if isinstance(obj, dict):
        return set(obj) | set().union(*(_all_keys(v) for v in obj.values()))
    if isinstance(obj, list):
        return set().union(*(_all_keys(v) for v in obj)) if obj else set()
    return set()


def _all_string_values(obj: Any):
    """Recursively yield all string leaf values in *obj*."""
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for v in obj.values():
            yield from _all_string_values(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _all_string_values(v)


def check_fleet_rows(rows: list[dict], fleet_id: str, max_count: int) -> tuple[bool, str]:
    """Validate the per-fleet ``rows`` list in a lifecycle response.

    Accepts:
    * At least 1 distinct vehicleId.
    * At most *max_count* distinct vehicleIds.
    * Every row's ``fleetId`` equals *fleet_id* (a missing or empty one fails).

    Returns ``(True, "")`` on success, ``(False, reason)`` on failure.
    """
    if not rows:
        return False, f"no rows for fleet {fleet_id!r}"
    vids = {r.get("vehicleId") for r in rows if r.get("vehicleId")}
    if not vids:
        return False, f"no vehicleId in rows for fleet {fleet_id!r}"
    if len(vids) > max_count:
        return False, (
            f"fleet {fleet_id!r}: {len(vids)} distinct vehicleIds > manifest "
            f"count {max_count}"
        )
    wrong = [r for r in rows if r.get("fleetId") != fleet_id]
    if wrong:
        return False, (
            f"fleet {fleet_id!r}: {len(wrong)} row(s) carry a "
            f"different or missing fleetId: {wrong[0].get('fleetId')!r}"
        )
    return True, ""


# ---------------------------------------------------------------------------
# Ephemeral Cognito user context manager
# ---------------------------------------------------------------------------

_READ_PREFIXES = ("Describe", "Get", "List", "Scan", "Query", "BatchGet")
_STS_CREDENTIAL_OPS = ("AssumeRole", "AssumeRoleWithWebIdentity", "AssumeRoleWithSAML")
_USER_PREFIX = "livetest-fi-scope-"
_ALLOWED_GROUPS = frozenset({"platform-admin", "fleet-operator"})
_USERNAME_OPS = ("AdminCreateUser", "AdminSetUserPassword", "AdminAddUserToGroup",
                 "AdminDeleteUser")


def install_guard(session: Any, *, apply: bool, usernames: set[str]) -> None:
    """Guard on *session*; build every client after this.

    Reads always pass. Under ``apply`` only the Cognito calls this run makes, for a
    username in *usernames* (the run adds each one before creating it), pass.
    """
    ev = session.events

    def _before_call(model, **_kw: Any) -> None:
        svc, name = model.service_model.service_name, model.name
        if name.startswith(_READ_PREFIXES):
            return
        if svc == "sts" and name in _STS_CREDENTIAL_OPS:
            return
        if apply and svc == "cognito-idp" and name in _USERNAME_OPS + ("InitiateAuth",):
            return  # parameters checked below
        raise RuntimeError(f"ReadOnlyViolation: refused {svc}:{name}" + ("" if apply else " (dry run)"))

    def _check_user(params: dict, **_kw: Any) -> None:
        if params.get("Username") not in usernames:
            raise RuntimeError("ReadOnlyViolation: Cognito call for a user this run did not make")

    def _check_group(params: dict, **_kw: Any) -> None:
        _check_user(params)
        if params.get("GroupName") not in _ALLOWED_GROUPS:
            raise RuntimeError("ReadOnlyViolation: AdminAddUserToGroup group not allowed")

    def _check_auth(params: dict, **_kw: Any) -> None:
        if params.get("AuthFlow") != "USER_PASSWORD_AUTH" or \
                (params.get("AuthParameters") or {}).get("USERNAME") not in usernames:
            raise RuntimeError("ReadOnlyViolation: InitiateAuth for a user this run did not make")

    ev.register_first("before-call.*.*", _before_call)
    for op in ("AdminCreateUser", "AdminSetUserPassword", "AdminDeleteUser"):
        ev.register_first(f"before-parameter-build.cognito-idp.{op}", _check_user)
    ev.register_first("before-parameter-build.cognito-idp.AdminAddUserToGroup", _check_group)
    ev.register_first("before-parameter-build.cognito-idp.InitiateAuth", _check_auth)


class _Cleanup:
    """Deletes the users this run created; SIGTERM runs it and then exits."""

    def __init__(self, idp: Any, pool_id: str) -> None:
        self._idp = idp
        self._pool_id = pool_id
        self._created: list[str] = []
        self._done = False
        self._prev = signal.signal(signal.SIGTERM, self._on_term)

    def _on_term(self, *_: Any) -> None:
        self._run()
        raise SystemExit(1)

    def track(self, username: str) -> None:
        self._created.append(username)

    def _run(self) -> None:
        if self._done:
            return
        self._done = True
        signal.signal(signal.SIGTERM, signal.SIG_IGN)  # a second SIGTERM can't cut cleanup short
        for u in self._created:
            try:
                self._idp.admin_delete_user(UserPoolId=self._pool_id, Username=u)
                print(f"  cleanup: deleted {u.split('@')[0]}@…")
            except Exception as exc:  # noqa: BLE001
                if type(exc).__name__ == "UserNotFoundException":
                    continue  # never created (create failed or was cut short)
                print(
                    f"  cleanup: FAILED to delete {u.split('@')[0]}@…: "
                    f"{type(exc).__name__}",
                    file=sys.stderr,
                )

    def close(self) -> None:
        try:
            self._run()
        finally:
            signal.signal(signal.SIGTERM, self._prev)


@contextlib.contextmanager
def principal(
    cleanup: _Cleanup,
    usernames: set[str],
    idp: Any,
    pool_id: str,
    client_id: str,
    label: str,
    groups: list[str],
    fleet_ids: str | None,
):
    """Create an ephemeral Cognito user and yield its ID token.

    The username is added to the guard's set and to *cleanup* before the create
    call, so a create whose response is lost, or a SIGTERM, still deletes it.
    Deletion runs in the caller's ``cleanup.close()``.
    """
    username = (
        f"{_USER_PREFIX}{label}-{int(time.time())}-{secrets.token_hex(3)}"
        "@example.invalid"
    )
    password = f"Lv{secrets.token_urlsafe(18)}!9Qz"
    attrs = [
        {"Name": "email", "Value": username},
        {"Name": "email_verified", "Value": "true"},
    ]
    if fleet_ids is not None:
        attrs.append({"Name": "custom:fleetIds", "Value": fleet_ids})
    usernames.add(username)
    cleanup.track(username)
    idp.admin_create_user(
        UserPoolId=pool_id, Username=username, MessageAction="SUPPRESS", UserAttributes=attrs,
    )
    idp.admin_set_user_password(
        UserPoolId=pool_id, Username=username, Password=password, Permanent=True
    )
    for g in groups:
        idp.admin_add_user_to_group(UserPoolId=pool_id, Username=username, GroupName=g)
    auth = idp.initiate_auth(
        ClientId=client_id,
        AuthFlow="USER_PASSWORD_AUTH",
        AuthParameters={"USERNAME": username, "PASSWORD": password},
    )
    print(f"  principal {label}: groups={groups} fleetIds={fleet_ids!r} (ephemeral)")
    yield auth["AuthenticationResult"]["IdToken"]


# ---------------------------------------------------------------------------
# HTTP client (deployed CMS API)
# ---------------------------------------------------------------------------

class DeployedCms:
    """Call CMS's deployed API Gateway."""

    def __init__(self, base: str) -> None:
        self.base = base.rstrip("/")

    def get(
        self,
        path: str,
        token: str,
        query: dict[str, str] | None = None,
    ) -> tuple[int, dict]:
        qs = ("?" + urllib.parse.urlencode(query)) if query else ""
        url = self.base + path + qs
        req = urllib.request.Request(
            url,
            method="GET",
            headers={
                "Authorization": token,
                "Content-Type": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=45) as r:
                raw = r.read()
                return r.status, json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            try:
                return exc.code, json.loads(raw) if raw else {}
            except ValueError:
                return exc.code, {"raw": raw[:200].decode(errors="replace")}


# ---------------------------------------------------------------------------
# Results tracker
# ---------------------------------------------------------------------------

class Results:
    def __init__(self) -> None:
        self.rows: list[tuple[str, str, str]] = []

    def check(self, item: str, ok: bool, detail: str) -> bool:
        status = "PASS" if ok else "FAIL"
        self.rows.append((item, status, detail))
        print(f"  [{status}] {item}: {detail}", flush=True)
        return ok

    @property
    def failed(self) -> list[tuple[str, str, str]]:
        return [r for r in self.rows if r[1] == "FAIL"]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _cfn_output(cfn: Any, stack: str, key: str) -> str:
    outs = cfn.describe_stacks(StackName=stack)["Stacks"][0]["Outputs"]
    return next(o["OutputValue"] for o in outs if o["OutputKey"] == key)


def _password_client(idp: Any, pool_id: str) -> str:
    """Return the first app client that allows USER_PASSWORD_AUTH and has no secret."""
    kw: dict = {"UserPoolId": pool_id, "MaxResults": 60}
    while True:
        page = idp.list_user_pool_clients(**kw)
        for c in page.get("UserPoolClients", []):
            desc = idp.describe_user_pool_client(
                UserPoolId=pool_id, ClientId=c["ClientId"]
            )["UserPoolClient"]
            if "ALLOW_USER_PASSWORD_AUTH" not in (desc.get("ExplicitAuthFlows") or []):
                continue
            if desc.get("ClientSecret"):
                continue  # SECRET_HASH not implemented; skip clients with a secret
            return c["ClientId"]
        token = page.get("NextToken")
        if not token:
            break
        kw["NextToken"] = token
    raise SystemExit(f"no app client on {pool_id} allows USER_PASSWORD_AUTH without a secret")


def _fleet_ids_string() -> str:
    return ",".join(sorted(_FLEET_SLUGS))


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def vehicle_counts(ddb: Any, stage: str) -> dict[str, int]:
    """CMS ``vehicles`` rows per demo slug (one paginated COUNT scan per slug)."""
    out: dict[str, int] = {}
    for slug in sorted(_FLEET_SLUGS):
        kw: dict[str, Any] = {
            "TableName": f"cms-{stage}-storage-vehicles",
            "Select": "COUNT",
            "FilterExpression": "#f = :s",
            "ExpressionAttributeNames": {"#f": "fleetId"},
            "ExpressionAttributeValues": {":s": {"S": slug}},
        }
        n = 0
        while True:
            page = ddb.scan(**kw)
            n += page.get("Count", 0)
            if not page.get("LastEvaluatedKey"):
                break
            kw["ExclusiveStartKey"] = page["LastEvaluatedKey"]
        out[slug] = n
    return out


def _session(region: str, *, apply: bool, usernames: set[str]) -> Any:
    import boto3  # noqa: PLC0415

    sess = boto3.Session(region_name=region)
    install_guard(sess, apply=apply, usernames=usernames)
    return sess


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument(
        "--apply", action="store_true",
        help="Create ephemeral Cognito users and call the deployed API (requires LIVE_TESTS=1)",
    )
    ap.add_argument("--stage", required=True, choices=(_STAGE,))
    ap.add_argument("--account-id", required=True)
    ap.add_argument("--region", default=_REGION)
    args = ap.parse_args(argv)
    if not re.fullmatch(r"[0-9]{12}", args.account_id):
        ap.error("--account-id must be 12 digits")

    if args.apply and os.environ.get("LIVE_TESTS") != "1":
        print(
            "SKIPPED: set LIVE_TESTS=1. Creates ephemeral Cognito users and "
            "reads the deployed FI lifecycle API.",
            file=sys.stderr,
        )
        return 2
    if not args.apply:
        readonly_guard.install_process_guard()

    usernames: set[str] = set()
    sess = _session(args.region, apply=args.apply, usernames=usernames)
    sts = sess.client("sts")
    cfn = sess.client("cloudformation")
    idp = sess.client("cognito-idp")
    ddb = sess.client("dynamodb")
    try:
        caller = sts.get_caller_identity()["Account"]
    except Exception as exc:  # noqa: BLE001 (expired/missing credentials, endpoint errors)
        print(f"REFUSED: sts:GetCallerIdentity failed ({type(exc).__name__})", file=sys.stderr)
        return 2
    if caller != args.account_id:
        print(f"REFUSED: credentials are for account {caller}, not --account-id {args.account_id}",
              file=sys.stderr)
        return 2
    if not args.apply:
        _dry_run(args.stage, args.region, cfn, idp)
        return 0
    return _apply(args.stage, cfn, idp, ddb, usernames)


def _dry_run(stage: str, region: str, cfn: Any, idp: Any) -> None:
    """Print the plan without creating any users."""
    api_endpoint = _cfn_output(cfn, f"cms-{stage}-ui", "APIEndpoint")
    pool_id = _cfn_output(cfn, f"cms-{stage}-ui", "UserPoolId")
    client_id = _password_client(idp, pool_id)
    print("DRY-RUN plan (no users created, no API calls made):")
    print(f"  stage       = {stage}")
    print(f"  region      = {region}")
    print(f"  endpoint    = {api_endpoint}")
    print(f"  password-auth app client found: {bool(client_id)}")
    print(f"  route       = GET {_LIFECYCLE_PATH}")
    print("  users to create (platform-admin + fleet-operator):")
    print(f"    {_USER_PREFIX}admin-<stamp>@example.invalid  [platform-admin]")
    print(
        f"    {_USER_PREFIX}op-<stamp>@example.invalid  "
        f"[fleet-operator, fleetIds={_fleet_ids_string()!r}]"
    )
    print("  checks: every call 200; scope=adp == no scope; per-fleet rows; population; counts")
    print("  To run: LIVE_TESTS=1 python3 … --stage staging --account-id <id> --apply")


def _apply(stage: str, cfn: Any, idp: Any, ddb: Any, usernames: set[str]) -> int:  # noqa: C901
    api_endpoint = _cfn_output(cfn, f"cms-{stage}-ui", "APIEndpoint")
    pool_id = _cfn_output(cfn, f"cms-{stage}-ui", "UserPoolId")
    client_id = _password_client(idp, pool_id)

    cms = DeployedCms(api_endpoint)
    res = Results()
    cleanup = _Cleanup(idp, pool_id)
    fleet_ids_str = _fleet_ids_string()
    print(f"run {int(time.time())}: endpoint={api_endpoint}")

    try:
        with (
            principal(cleanup, usernames, idp, pool_id, client_id, "admin",
                      ["platform-admin"], None) as tok_admin,
            principal(cleanup, usernames, idp, pool_id, client_id, "op",
                      ["fleet-operator"], fleet_ids_str) as tok_op,
        ):
            print("\n1. Portal-wide scope=adp parity (platform-admin)")
            s_plain, body_plain, s_scoped, body_scoped, moved_1c = _parity_pair(
                cms, _LIFECYCLE_PATH, tok_admin, None, {"scope": "adp"}
            )
            res.check("1a-plain-200", s_plain == 200, f"status={s_plain}")
            res.check("1b-scoped-200", s_scoped == 200, f"status={s_scoped}")
            # A moved snapshot is still compared (rows sorted, timestamps stripped): a
            # refresh with unchanged data stays equal, so the check is never skipped.
            eq_1c = s_plain == s_scoped == 200 and bodies_equal_except_computed(body_plain, body_scoped)
            res.check(
                "1c-bodies-equal", eq_1c,
                ("not compared (non-200)" if not s_plain == s_scoped == 200
                 else "equal apart from computedAt/checkedAt" if eq_1c
                 else f"differ at {first_difference(body_plain, body_scoped)!r}")
                + ("; snapshot moved in every try" if moved_1c else ""),
            )
            portal_fleets = {r.get("fleetId") for r in (body_plain.get("rows") or [])}
            missing = sorted(set(_FLEET_SLUGS) - portal_fleets)
            res.check("1d-portal-rows-have-demo-fleets", not missing,
                      f"missing {missing}" if missing else "all four present")

            print("\n2. Population block (admin)")
            pop_admin = body_plain.get("population")
            ok, reason = population_ok(pop_admin)
            res.check("2a-population-non-null", pop_admin is not None,
                      "population is None" if pop_admin is None else "present")
            res.check("2b-population-no-per-vehicle-data", ok, reason or "no per-vehicle data")

            print("\n3. Per-fleet rows (fleet-operator), with and without scope=adp")
            pop_op = None
            for slug, max_count in sorted(_FLEET_SLUGS.items()):
                s, body, s2, body2, moved_scope = _parity_pair(
                    cms, _LIFECYCLE_PATH, tok_op, {"fleetId": slug}, {"fleetId": slug, "scope": "adp"}
                )
                rows = body.get("rows") or []
                rows_ok, rows_reason = check_fleet_rows(rows, slug, max_count)
                res.check(f"3-{slug}-200", s == 200 and s2 == 200, f"status={s}/{s2}")
                eq_3 = s == s2 == 200 and bodies_equal_except_computed(body, body2)
                res.check(f"3-{slug}-scope-equal", eq_3,
                          ("not compared (non-200)" if not s == s2 == 200 else "equal" if eq_3
                           else f"differ at {first_difference(body, body2)!r}")
                          + ("; snapshot moved in every try" if moved_scope else ""))
                res.check(
                    f"3-{slug}-rows", rows_ok,
                    rows_reason or f"{len(rows)} rows, "
                    f"{len({r.get('vehicleId') for r in rows})} distinct vehicleIds (manifest {max_count})",
                )
                if pop_op is None:
                    pop_op = body.get("population")

            print("\n4. Population equal for admin and fleet-operator")
            res.check("4a-pop-op-non-null", pop_op is not None,
                      "fleet-operator population is None" if pop_op is None else "present")
            both = pop_admin is not None and pop_op is not None
            eq_4 = both and bodies_equal_except_computed({"p": pop_admin}, {"p": pop_op})
            same = both and pop_admin.get("computedAt") == pop_op.get("computedAt")
            res.check(
                "4b-pop-equal", eq_4,
                ("not compared" if not both else "equal" if eq_4 else "differ")
                + ("" if not both else "; same population.computedAt" if same
                   else "; population.computedAt differs"),
            )

            print("\n5. CMS vehicles per demo fleet")
            counts = vehicle_counts(ddb, stage)
            for slug, want in sorted(_FLEET_SLUGS.items()):
                res.check(f"5-{slug}-vehicles", counts.get(slug) == want,
                          f"{counts.get(slug)} (expected {want})")
    finally:
        print("\nCleanup")
        cleanup.close()

    print("\nSummary")
    for item, status, detail in res.rows:
        print(f"  {status:4}  {item:40}  {detail}")
    failed = res.failed
    print(
        f"\n{'FAIL' if failed else 'PASS'}: "
        f"{sum(r[1] == 'PASS' for r in res.rows)} passed, {len(failed)} failed"
    )
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
