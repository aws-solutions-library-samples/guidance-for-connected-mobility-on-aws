#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Sweep and check ``CMS-Vehicle-IoT-Policy-Sim`` on CMS vehicle certificates.

Issue: ``issues/2026-12-17-device-policy-sim-client-ids-any-cert`` (report.md § Fix design,
"Rollout order"). ``CMS-Vehicle-IoT-Policy-Scoped`` is narrowed to ``client/<thing>``, and the
simulator client IDs (``<thing>-sim``, ``<thing>-sim-*``) move to ``CMS-Vehicle-IoT-Policy-Sim``.
Before the narrowed scoped document is live, every certificate a simulator may use must hold
the sim policy, or that simulator stops connecting.

Which certificates (the "stored-key" set):
  Every row of ``cms-{stage}-storage-vehicle-certificates`` whose key CMS stores in Secrets
  Manager: ``certSecretArn`` set, ``certificateId`` set and equal to ``certSecretCertificateId``
  (the rule ``simulation_lambda`` uses before it hands a simulator the secret), and the secret
  exists and is not scheduled for deletion (``DescribeSecret``; the secret value is never read).
  From each such row: the live ``certificateArn``, plus ``rotationOldCertificateArn`` and
  ``oldCertificateArn`` when set (a simulator started before a rotation or re-VIN still holds
  that key). Only certificates whose status is ACTIVE count. Rows that fail the rule are
  counted and skipped: no simulator can be handed their key.

Modes (exactly one):
  --sweep   Dry run unless --apply. Makes the sim policy current (create, or publish the
            rendered document as the new default version on drift) and attaches it to every
            stored-key certificate that lacks it. Idempotent. --apply needs --account-id.
  --publish-scoped
            Dry run unless --apply. Publishes this commit's ``render_device_policy`` (the narrowed
            scoped document) as the scoped policy's default version. Refuses (exit 1, nothing
            written) unless the sim policy is current and every stored-key certificate holds it,
            so no simulator loses its client IDs. Also refuses when the stored-key set is
            empty (a missing permission or a changed table must not pass vacuously) unless
            --allow-empty. --apply needs --account-id.
  --check   Read-only. Exit 1 if any of these fail:
            (a) with --expect-narrow: the scoped policy's default version equals this commit's
                ``render_device_policy(stage)``; and no statement grants ``iot:Connect`` beyond
                ``client/<thing>`` or without the rendered connect statement's ``Condition``
                (IsAttached), and no resource names ``-sim``. A statement grants ``iot:Connect``
                when it is an Allow whose Action matches ``iot:Connect`` as a case-insensitive
                wildcard (``iot:Connect``, ``iot:Conn*``, ``iot:*``, ``i*``, ``*``), or an Allow
                with ``NotAction`` that does not match ``iot:Connect``. Without --expect-narrow
                (before the narrowing) it is reported only.
            (b) the sim policy exists with the rendered document as its default version, and
                every stored-key certificate holds it. Fails on 0 stored-key certificates
                unless --allow-empty.
            (c) with --sim-client-log-days N: every thing seen connecting as a ``-sim*`` client
                ID in the IoT lifecycle processor's logs in the last N days has a stored-key
                certificate that holds the sim policy. The processor logs
                ``Connected device: <clientId>`` for every connected event, ``-sim`` IDs
                included (``iot_lifecycle_events/lambda_function.py`` handle_connected_event).
                Fails when it sees 0 things (the log format or filter may have stopped
                matching) unless --allow-empty.
  --allow-empty
            --check and --publish-scoped only: a stage with no simulated cars. Turns the three
            "empty" failures above (publish-scoped's empty set, (b) on 0 certs, (c) on 0 things)
            back into passes.

Output names certificates and things as ``...<last4>`` only; never an ARN or a key.

Usage (from deployment/):
    .venv/bin/python scripts/sim_device_policy.py --stage staging --region us-west-2 --sweep
    .venv/bin/python scripts/sim_device_policy.py --stage staging --region us-west-2 --sweep \\
        --apply --account-id <ACCOUNT_ID>
    .venv/bin/python scripts/sim_device_policy.py --stage staging --region us-west-2 --check \\
        [--expect-narrow] [--sim-client-log-days 14] [--allow-empty]
    .venv/bin/python scripts/sim_device_policy.py --stage staging --region us-west-2 --publish-scoped \\
        [--apply --account-id <ACCOUNT_ID>] [--allow-empty]

Exit codes: 0 success; 1 a check failed or an AWS call failed; 2 argument or account error.
"""
from __future__ import annotations

import argparse
import fnmatch
import json
import os
import re
import sys
import time
from typing import Callable, Iterable

import boto3
from botocore.exceptions import ClientError

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
_HANDLER_DIR = os.path.join(_REPO_ROOT, "modules", "cms_ui", "source", "handlers", "main_api")
if _HANDLER_DIR not in sys.path:
    sys.path.insert(0, _HANDLER_DIR)
_SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

import readonly_guard  # noqa: E402
from iot_device_policy import (  # noqa: E402
    SCOPED_POLICY_NAME,
    SIM_POLICY_NAME,
    ensure_policy_current,
    render_device_policy,
    render_sim_policy,
)

# The writes --sweep --apply may make (ensure_policy_current + attach). Everything else is refused.
APPLY_WRITES = frozenset({
    "CreatePolicy", "CreatePolicyVersion", "DeletePolicyVersion", "AttachPrincipalPolicy",
})
# --publish-scoped --apply: ensure_policy_current only; it attaches nothing.
PUBLISH_WRITES = frozenset({"CreatePolicy", "CreatePolicyVersion", "DeletePolicyVersion"})

_OLD_CERT_ATTRS = ("rotationOldCertificateArn", "oldCertificateArn")
_CONNECT = "iot:connect"
_THING_VAR = "${iot:Connection.Thing.ThingName}"
_NARROW_CONNECT = {"arn:aws:iot:*:*:client/" + _THING_VAR}
_MAX_PAGES = 1000
# "Connected device: <thing>-sim" or "...-sim-<run>" (handle_connected_event's log line).
_SIM_CONNECT_RE = re.compile(r"Connected device: ([A-Za-z0-9_:.]+?)-sim(?:-[A-Za-z0-9_:.\-]*)?(?![A-Za-z0-9_:.\-])")
_SIM_LOG_FILTER = '"Connected device" "-sim"'


def tail(value: str) -> str:
    """``...<last4>``: how this tool names a certificate or a thing."""
    return "..." + (value or "")[-4:]


def _cert_id(cert_arn: str) -> str:
    return cert_arn.rsplit("/", 1)[-1]


def _s(item: dict, key: str) -> str:
    val = item.get(key)
    if isinstance(val, dict):
        return val.get("S", "") or ""
    return val or ""


def _pages(call: Callable, result_key: str, token_in: str, token_out: str, **kwargs) -> list:
    """Every page of a list call; raises on a repeated token or past ``_MAX_PAGES``."""
    out: list = []
    seen: set = set()
    for _ in range(_MAX_PAGES):
        resp = call(**kwargs)
        out.extend(resp.get(result_key, []))
        token = resp.get(token_out)
        if not token:
            return out
        if token in seen:
            raise RuntimeError(f"{result_key}: repeated page token")
        seen.add(token)
        kwargs[token_in] = token
    raise RuntimeError(f"{result_key}: more than {_MAX_PAGES} pages")


def _scan(ddb, table: str) -> list[dict]:
    rows: list[dict] = []
    kw: dict = {"TableName": table}
    for _ in range(_MAX_PAGES):
        resp = ddb.scan(**kw)
        rows.extend(resp.get("Items", []))
        lek = resp.get("LastEvaluatedKey")
        if not lek:
            return rows
        kw["ExclusiveStartKey"] = lek
    raise RuntimeError(f"scan {table}: more than {_MAX_PAGES} pages")


def _secret_usable(sm, secret_arn: str) -> bool:
    """The secret exists and is not scheduled for deletion. Metadata only."""
    try:
        desc = sm.describe_secret(SecretId=secret_arn)
    except ClientError as exc:
        if exc.response["Error"]["Code"] == "ResourceNotFoundException":
            return False
        raise
    return desc.get("DeletedDate") is None


def stored_key_certs(ddb, sm, iot, table: str) -> tuple[list[tuple[str, str]], dict]:
    """``([(thing, cert_arn), ...], counts)`` for every ACTIVE stored-key certificate.

    See the module docstring for the rule. ``counts`` has rows, stored_key_rows,
    skipped_no_secret, skipped_out_of_sync, skipped_secret_gone, inactive.
    """
    counts = {"rows": 0, "stored_key_rows": 0, "skipped_no_secret": 0,
              "skipped_out_of_sync": 0, "skipped_secret_gone": 0, "inactive": 0}
    certs: list[tuple[str, str]] = []
    seen: set[str] = set()
    for item in _scan(ddb, table):
        counts["rows"] += 1
        secret_arn = _s(item, "certSecretArn")
        cert_id = _s(item, "certificateId")
        live = _s(item, "certificateArn")
        if not secret_arn:
            counts["skipped_no_secret"] += 1
            continue
        if not cert_id or not live or _s(item, "certSecretCertificateId") != cert_id:
            counts["skipped_out_of_sync"] += 1
            continue
        if not _secret_usable(sm, secret_arn):
            counts["skipped_secret_gone"] += 1
            continue
        counts["stored_key_rows"] += 1
        thing = _s(item, "thingName") or _s(item, "vin")
        for arn in [live] + [_s(item, a) for a in _OLD_CERT_ATTRS]:
            if not arn or arn in seen:
                continue
            seen.add(arn)
            try:
                status = iot.describe_certificate(certificateId=_cert_id(arn))[
                    "certificateDescription"].get("status")
            except ClientError as exc:
                if exc.response["Error"]["Code"] == "ResourceNotFoundException":
                    counts["inactive"] += 1
                    continue
                raise
            if status != "ACTIVE":
                counts["inactive"] += 1
                continue
            certs.append((thing, arn))
    return certs, counts


def attached_policies(iot, cert_arn: str) -> list[str]:
    return [p["policyName"] for p in _pages(
        iot.list_attached_policies, "policies", "marker", "nextMarker", target=cert_arn)]


def _canonical(doc) -> str:
    if isinstance(doc, str):
        doc = json.loads(doc)
    return json.dumps(doc, sort_keys=True, separators=(",", ":"))


def default_document(iot, policy_name: str) -> dict | None:
    """The policy's default version document, or None if the policy does not exist."""
    try:
        resp = iot.get_policy(policyName=policy_name)
    except ClientError as exc:
        if exc.response["Error"]["Code"] == "ResourceNotFoundException":
            return None
        raise
    return json.loads(resp["policyDocument"])


def _as_list(value) -> list:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def _matches_connect(patterns) -> bool:
    """Some IAM action pattern in *patterns* matches ``iot:Connect`` (case-insensitive wildcard)."""
    return any(fnmatch.fnmatchcase(_CONNECT, str(p).lower()) for p in _as_list(patterns))


def grants_connect(st: dict) -> bool:
    """*st* is an Allow statement that grants ``iot:Connect``.

    By Action: any pattern that matches it (``iot:Conn*``, ``iot:*``, ``i*``, ``*``). By
    NotAction: every action except the listed ones, so it grants Connect unless one of them
    matches ``iot:Connect``.
    """
    if st.get("Effect") != "Allow":
        return False
    if "NotAction" in st:
        return not _matches_connect(st.get("NotAction"))
    return _matches_connect(st.get("Action"))


def _rendered_connect_condition(stage: str):
    """The ``Condition`` of ``render_device_policy(stage)``'s connect statement."""
    for st in _as_list(render_device_policy(stage).get("Statement")):
        if grants_connect(st):
            return st.get("Condition")
    raise RuntimeError("render_device_policy has no iot:Connect statement")


def wide_connect_findings(doc: dict, *, stage: str = "staging") -> list[str]:
    """Why *doc* (the scoped policy) is not narrow; empty when it is.

    Narrow: every statement that grants ``iot:Connect`` (see ``grants_connect``) names only
    ``client/<thing>`` and carries the same ``Condition`` as ``render_device_policy(stage)``'s
    connect statement, and no resource anywhere names ``-sim``.
    """
    want_condition = _canonical(_rendered_connect_condition(stage) or {})
    findings: list[str] = []
    for i, st in enumerate(_as_list(doc.get("Statement"))):
        resources = [str(r) for r in _as_list(st.get("Resource"))]
        if any("-sim" in r for r in resources):
            findings.append(f"statement {i} names a -sim resource")
        if not grants_connect(st):
            continue
        extra = set(resources) - _NARROW_CONNECT
        if extra or not resources or st.get("NotResource") is not None:
            findings.append(f"statement {i} grants iot:Connect beyond client/<thing> "
                            f"({len(extra)} other resource(s))")
        if _canonical(st.get("Condition") or {}) != want_condition:
            findings.append(f"statement {i} grants iot:Connect with a Condition that differs from the "
                            f"rendered Condition")
    return findings


# ── --sweep ───────────────────────────────────────────────────────────────────

def sweep(iot, ddb, sm, *, stage: str, table: str, apply: bool, out=print) -> int:
    """Make the sim policy current and attach it where missing. Returns an exit code."""
    mode = "APPLY" if apply else "DRY-RUN"
    desired = render_sim_policy(stage)
    live = default_document(iot, SIM_POLICY_NAME)
    if live is None:
        state = "absent"
    elif _canonical(live) != _canonical(desired):
        state = "drift"
    else:
        state = "current"
    if apply:
        if state != "current":
            ensure_policy_current(iot, SIM_POLICY_NAME, desired)
        out(f"sweep {mode}: {SIM_POLICY_NAME} was {state}; now current")
    else:
        verb = {"absent": "would create", "drift": "would publish a new default version",
                "current": "current"}[state]
        out(f"sweep {mode}: {SIM_POLICY_NAME} {state}: {verb}")

    certs, counts = stored_key_certs(ddb, sm, iot, table)
    holding = missing = attached = errors = 0
    for _thing, arn in certs:
        if SIM_POLICY_NAME in attached_policies(iot, arn):
            holding += 1
            continue
        missing += 1
        if not apply:
            out(f"  sweep {mode}: would attach to cert {tail(_cert_id(arn))}")
            continue
        try:
            iot.attach_principal_policy(policyName=SIM_POLICY_NAME, principal=arn)
            attached += 1
            out(f"  sweep {mode}: attached to cert {tail(_cert_id(arn))}")
        except ClientError as exc:
            errors += 1
            out(f"  sweep {mode}: ERROR cert {tail(_cert_id(arn))}: {exc.response['Error']['Code']}")
    out(f"sweep {mode}: {counts['rows']} rows, {counts['stored_key_rows']} stored-key rows "
        f"(skipped: {counts['skipped_no_secret']} no secret, {counts['skipped_out_of_sync']} "
        f"out of sync, {counts['skipped_secret_gone']} secret gone), {len(certs)} ACTIVE certs "
        f"({counts['inactive']} inactive or gone), {holding} already hold the sim policy, "
        f"{missing} lacked it, {attached} attached, {errors} errors")
    return 1 if errors else 0


# ── --publish-scoped ──────────────────────────────────────────────────────────

def publish_scoped(iot, ddb, sm, *, stage: str, table: str, apply: bool, out=print,
                   allow_empty: bool = False) -> int:
    """Publish the narrowed scoped document once every stored-key cert holds the sim policy.

    Refuses on an empty stored-key set unless *allow_empty* (a stage with no simulated cars).
    """
    mode = "APPLY" if apply else "DRY-RUN"
    sim_doc = default_document(iot, SIM_POLICY_NAME)
    if sim_doc is None or _canonical(sim_doc) != _canonical(render_sim_policy(stage)):
        out(f"publish-scoped {mode}: REFUSED: {SIM_POLICY_NAME} is absent or not current (run --sweep --apply)")
        return 1
    certs, counts = stored_key_certs(ddb, sm, iot, table)
    if not certs and not allow_empty:
        out(f"publish-scoped {mode}: REFUSED: 0 ACTIVE stored-key certs ({counts['rows']} rows, "
            f"{counts['stored_key_rows']} stored-key rows); pass --allow-empty if this stage has "
            f"no simulated cars")
        return 1
    lacking = [arn for _t, arn in certs if SIM_POLICY_NAME not in attached_policies(iot, arn)]
    if lacking:
        out(f"publish-scoped {mode}: REFUSED: {len(lacking)} of {len(certs)} ACTIVE stored-key certs "
            f"lack {SIM_POLICY_NAME} (run --sweep --apply)")
        return 1
    desired = render_device_policy(stage)
    live = default_document(iot, SCOPED_POLICY_NAME)
    state = "absent" if live is None else ("current" if _canonical(live) == _canonical(desired) else "drift")
    if not apply:
        out(f"publish-scoped {mode}: {SCOPED_POLICY_NAME} {state}"
            + ("" if state == "current" else ": would publish the narrowed document"))
        return 0
    if state != "current":
        ensure_policy_current(iot, SCOPED_POLICY_NAME, desired)
    out(f"publish-scoped {mode}: {SCOPED_POLICY_NAME} was {state}; now current "
        f"({len(certs)} stored-key certs hold {SIM_POLICY_NAME})")
    return 0


# ── --check ───────────────────────────────────────────────────────────────────

def lifecycle_log_group(cfn, stage: str) -> str:
    """``/aws/lambda/<fn>`` of the IoT lifecycle processor (stack ``cms-{stage}-iot``)."""
    resources = _pages(cfn.list_stack_resources, "StackResourceSummaries", "NextToken",
                       "NextToken", StackName=f"cms-{stage}-iot")
    names = [r["PhysicalResourceId"] for r in resources
             if r.get("ResourceType") == "AWS::Lambda::Function"
             and r.get("LogicalResourceId", "").startswith("IoTLifecycleProcessor")]
    if len(names) != 1:
        raise RuntimeError(f"cms-{stage}-iot: {len(names)} IoTLifecycleProcessor functions, need 1")
    return f"/aws/lambda/{names[0]}"


def sim_things_from_logs(logs, log_group: str, days: int, now_ms: int | None = None) -> set[str]:
    """Things seen connecting as ``<thing>-sim`` / ``<thing>-sim-*`` in the last *days* days."""
    now_ms = int(time.time() * 1000) if now_ms is None else now_ms
    events = _pages(logs.filter_log_events, "events", "nextToken", "nextToken",
                    logGroupName=log_group, startTime=now_ms - days * 86_400_000,
                    filterPattern=_SIM_LOG_FILTER)
    things: set[str] = set()
    for ev in events:
        for m in _SIM_CONNECT_RE.finditer(ev.get("message", "")):
            things.add(m.group(1))
    return things


def check(iot, ddb, sm, *, stage: str, table: str, expect_narrow: bool,
          logs=None, cfn=None, sim_client_log_days: int | None = None,
          out=print, now_ms: int | None = None, allow_empty: bool = False) -> int:
    """Run checks (a), (b) and optionally (c). Returns 0 if all enforced checks pass, else 1.

    *allow_empty*: (b) passes on 0 stored-key certs and (c) on 0 things seen.
    """
    failed = False

    # (a) the scoped policy's default version is narrow.
    scoped = default_document(iot, SCOPED_POLICY_NAME)
    if scoped is None:
        findings = [f"{SCOPED_POLICY_NAME} does not exist"]
    else:
        findings = wide_connect_findings(scoped, stage=stage)
    rendered = scoped is not None and _canonical(scoped) == _canonical(render_device_policy(stage))
    if scoped is not None and not rendered and expect_narrow:
        findings.append(f"default version differs from this commit's render_device_policy({stage!r})")
    if findings:
        if expect_narrow:
            failed = True
            out(f"check (a) FAIL: {SCOPED_POLICY_NAME} default version is not narrow: "
                + "; ".join(findings))
        else:
            out(f"check (a) not enforced (no --expect-narrow): {SCOPED_POLICY_NAME} default "
                f"version still grants -sim or other client IDs: " + "; ".join(findings))
    else:
        out(f"check (a) PASS: {SCOPED_POLICY_NAME} default version connects as client/<thing> only")
    out(f"check (a) info: {SCOPED_POLICY_NAME} default version "
        f"{'equals' if rendered else 'differs from'} this commit's render_device_policy({stage!r})")

    # (b) the sim policy is current and every stored-key certificate holds it.
    sim_doc = default_document(iot, SIM_POLICY_NAME)
    if sim_doc is None:
        failed = True
        out(f"check (b) FAIL: {SIM_POLICY_NAME} does not exist (run --sweep --apply)")
    elif _canonical(sim_doc) != _canonical(render_sim_policy(stage)):
        failed = True
        out(f"check (b) FAIL: {SIM_POLICY_NAME} default version differs from render_sim_policy")
    certs, counts = stored_key_certs(ddb, sm, iot, table)
    holders: set[str] = set()
    lacking = 0
    for thing, arn in certs:
        if SIM_POLICY_NAME in attached_policies(iot, arn):
            holders.add(thing)
        else:
            lacking += 1
            out(f"  check (b): cert {tail(_cert_id(arn))} (thing {tail(thing)}) lacks {SIM_POLICY_NAME}")
    if lacking:
        failed = True
        out(f"check (b) FAIL: {lacking} of {len(certs)} ACTIVE stored-key certs lack {SIM_POLICY_NAME}")
    elif not certs and not allow_empty:
        failed = True
        out(f"check (b) FAIL: 0 ACTIVE stored-key certs ({counts['rows']} rows); pass "
            f"--allow-empty if this stage has no simulated cars")
    else:
        out(f"check (b) {'PASS' if sim_doc is not None else 'certs'}: {len(certs)} ACTIVE "
            f"stored-key certs ({counts['stored_key_rows']} rows) all hold {SIM_POLICY_NAME}")

    # (c) every thing seen as a -sim client holds a stored-key certificate with the sim policy.
    if sim_client_log_days is not None:
        group = lifecycle_log_group(cfn, stage)
        seen = sim_things_from_logs(logs, group, sim_client_log_days, now_ms=now_ms)
        uncovered = sorted(t for t in seen if t not in holders)
        for t in uncovered:
            out(f"  check (c): thing {tail(t)} connected as -sim* but no stored-key cert of it "
                f"holds {SIM_POLICY_NAME}")
        if uncovered:
            failed = True
            out(f"check (c) FAIL: {len(uncovered)} of {len(seen)} things seen as -sim* in the "
                f"last {sim_client_log_days} days are uncovered")
        elif not seen and not allow_empty:
            failed = True
            out(f"check (c) FAIL: 0 things seen as -sim* in the last {sim_client_log_days} days "
                f"(log format or filter changed?); pass --allow-empty if this stage has no "
                f"simulated cars")
        else:
            out(f"check (c) PASS: {len(seen)} things seen as -sim* in the last "
                f"{sim_client_log_days} days all covered")

    out(f"check: {'FAIL' if failed else 'PASS'}")
    return 1 if failed else 0


# ── CLI ───────────────────────────────────────────────────────────────────────

def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0],
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--stage", required=True)
    p.add_argument("--region", required=True)
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--sweep", action="store_true")
    mode.add_argument("--check", action="store_true")
    mode.add_argument("--publish-scoped", dest="publish_scoped", action="store_true")
    p.add_argument("--apply", action="store_true", help="--sweep / --publish-scoped: make the writes")
    p.add_argument("--account-id", dest="account_id", default=None)
    p.add_argument("--expect-narrow", action="store_true",
                   help="--check only: fail if the scoped policy still grants -sim client IDs")
    p.add_argument("--sim-client-log-days", type=int, default=None,
                   help="--check only: also check things seen as -sim* in the last N days")
    p.add_argument("--allow-empty", dest="allow_empty", action="store_true",
                   help="--check / --publish-scoped only: pass on 0 stored-key certs and 0 "
                        "things seen as -sim* (a stage with no simulated cars)")
    return p


def main(argv: Iterable[str] | None = None, session_factory: Callable = boto3.Session) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if args.check and args.apply:
        parser.error("--apply is for --sweep / --publish-scoped only")
    if not args.check and (args.expect_narrow or args.sim_client_log_days is not None):
        parser.error("--expect-narrow and --sim-client-log-days are for --check only")
    if args.sweep and args.allow_empty:
        parser.error("--allow-empty is for --check / --publish-scoped only")
    if args.sim_client_log_days is not None and args.sim_client_log_days < 1:
        parser.error("--sim-client-log-days must be at least 1")
    if args.apply and not args.account_id:
        print("REFUSED: --apply needs --account-id", file=sys.stderr)
        return 2

    # Before any session or client exists (readonly_guard usage).
    if args.sweep and args.apply:
        readonly_guard.install_allowlist_guard(APPLY_WRITES)
    elif args.publish_scoped and args.apply:
        readonly_guard.install_allowlist_guard(PUBLISH_WRITES)
    else:
        readonly_guard.install_process_guard()

    session = session_factory(region_name=args.region)
    try:
        account = session.client("sts").get_caller_identity()["Account"]
        if args.account_id and account != args.account_id:
            print(f"REFUSED: credentials are for {tail(account)}, not --account-id "
                  f"{tail(args.account_id)}", file=sys.stderr)
            return 2
        iot = session.client("iot")
        ddb = session.client("dynamodb")
        sm = session.client("secretsmanager")
        table = f"cms-{args.stage}-storage-vehicle-certificates"
        mode = "sweep" if args.sweep else "publish-scoped" if args.publish_scoped else "check"
        print(f"{mode} stage={args.stage} region={args.region}")
        if args.sweep:
            return sweep(iot, ddb, sm, stage=args.stage, table=table, apply=args.apply)
        if args.publish_scoped:
            return publish_scoped(iot, ddb, sm, stage=args.stage, table=table, apply=args.apply,
                                  allow_empty=args.allow_empty)
        return check(iot, ddb, sm, stage=args.stage, table=table,
                     expect_narrow=args.expect_narrow,
                     logs=session.client("logs") if args.sim_client_log_days else None,
                     cfn=session.client("cloudformation") if args.sim_client_log_days else None,
                     sim_client_log_days=args.sim_client_log_days,
                     allow_empty=args.allow_empty)
    except ClientError as exc:
        print(f"ERROR: {exc.operation_name}: {exc.response['Error']['Code']}", file=sys.stderr)
        return 1
    except RuntimeError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
