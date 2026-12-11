#!/usr/bin/env python3
"""Read-only check: the UI stack's Federate IdP references its Secrets Manager secret and no
template holds the secret's value.

issues/2026-12-08-federate-secret-in-ui-template/. Run after a `make phase1` (deployed
template) or after a local synth (a cdk.out directory). Reads the secret from Secrets Manager
to search for it; never prints it (Cognito's copy is compared by SHA-256 digest). Exit 0 = PASS,
1 = FAIL, 2 = could not check.

  # deployed stack, plus Cognito holding the same secret as Secrets Manager:
  .venv/bin/python scripts/check_federate_template_reference.py --stage staging --check-cognito
  # a local synth output:
  .venv/bin/python scripts/check_federate_template_reference.py --stage staging --synth-dir cdk.out
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys

_IDP_TYPE = "AWS::Cognito::UserPoolIdentityProvider"


def _digest(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


def text_holds_value(text: str, value: str) -> bool:
    """True when ``value`` appears anywhere in ``text``."""
    return bool(value) and value in text


def idp_findings(template: dict, secret_id: str, version_id: str) -> list[str]:
    """Problems with the template's Federate IdP; empty list = the IdP is a pinned reference."""
    idps = {
        k: r.get("Properties", {}) for k, r in template.get("Resources", {}).items()
        if r.get("Type") == _IDP_TYPE
    }
    if len(idps) != 1:
        return [f"expected one {_IDP_TYPE}, found {len(idps)}"]
    (name, props), = idps.items()
    got = props.get("ProviderDetails", {}).get("client_secret")
    want = f"{{{{resolve:secretsmanager:{secret_id}:SecretString:client_secret::{version_id}}}}}"
    if not isinstance(got, str) or not got.startswith("{{resolve:secretsmanager:"):
        return [f"{name}.ProviderDetails.client_secret is a literal, not a reference"]
    if got != want:
        return [f"{name}.ProviderDetails.client_secret is {got!r}; expected {want!r}"]
    return []


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--stage", required=True)
    ap.add_argument("--region", default=os.environ.get("AWS_REGION", "us-west-2"))
    ap.add_argument("--secret-id", default=None,
                    help="default: cms-<stage>-federate-oidc")
    ap.add_argument("--synth-dir", default=None,
                    help="check every file of a local cloud assembly instead of the deployed stack")
    ap.add_argument("--check-cognito", action="store_true",
                    help="also check the pool's AmazonFederate provider holds the AWSCURRENT secret")
    args = ap.parse_args(argv)

    import boto3  # deferred so --help works without the venv

    secret_id = args.secret_id or f"cms-{args.stage}-federate-oidc"
    sm = boto3.client("secretsmanager", region_name=args.region)
    try:
        resp = sm.get_secret_value(SecretId=secret_id)
        version_id = resp["VersionId"]
        value = json.loads(resp["SecretString"])["client_secret"]
        if not isinstance(value, str) or not value:
            raise ValueError("empty client_secret")
    except Exception as exc:  # noqa: BLE001 - report and stop; nothing to compare against
        print(f"CANNOT CHECK: {secret_id} unreadable or has no client_secret: {type(exc).__name__}",
              file=sys.stderr)
        return 2
    findings: list[str] = []
    where = args.synth_dir or f"deployed cms-{args.stage}-ui"
    try:
        _check(args, boto3, secret_id, version_id, value, findings)
    except CannotCheck as exc:
        print(f"CANNOT CHECK: {exc}", file=sys.stderr)
        if not findings:
            return 2
    except Exception as exc:  # noqa: BLE001 - keep what was found; unknown errors never PASS
        print(f"ERROR during check: {type(exc).__name__}: {exc}", file=sys.stderr)
        if not findings:
            return 2
    if findings:
        print(f"FAIL ({where}, {secret_id} version {version_id}):")
        for f in findings:
            print(f"  - {f}")
        return 1
    print(f"PASS ({where}): IdP references {secret_id} version {version_id}; "
          "no template holds the secret" + ("; Cognito matches" if args.check_cognito else ""))
    return 0


class CannotCheck(Exception):
    """The stack or synth output is missing or unreadable: not a PASS (exit 2, or 1 when
    something was already found)."""


def _check(args, boto3, secret_id, version_id, value, findings) -> None:
    """Append every problem found to ``findings``. Raises CannotCheck when the stack or synth
    output is missing or unreadable."""
    from botocore.exceptions import ClientError

    stack = f"cms-{args.stage}-ui"
    if args.synth_dir:
        stack_file = os.path.join(args.synth_dir, f"{stack}.template.json")
        if not os.path.isfile(stack_file):
            raise CannotCheck(f"{stack_file} not found")
        with open(stack_file) as fh:
            ui_template = json.load(fh)
        for dirpath, _dirs, files in os.walk(args.synth_dir):
            for f in files:
                path = os.path.join(dirpath, f)
                if os.path.islink(path) or os.path.getsize(path) > 50 * 1024 * 1024:
                    continue
                with open(path, encoding="utf-8", errors="replace") as fh:
                    if text_holds_value(fh.read(), value):
                        findings.append(f"{os.path.relpath(path, args.synth_dir)} holds the secret")
    else:
        cfn = boto3.client("cloudformation", region_name=args.region)
        try:
            body = cfn.get_template(StackName=stack, TemplateStage="Original")["TemplateBody"]
        except ClientError as exc:
            raise CannotCheck(f"get-template {stack}: {exc}") from exc
        text = body if isinstance(body, str) else json.dumps(body)
        ui_template = json.loads(text)
        if text_holds_value(text, value):
            findings.append(f"deployed {stack} template holds the secret")

    findings += idp_findings(ui_template, secret_id, version_id)

    if args.check_cognito:
        idp = boto3.client("cognito-idp", region_name=args.region)
        cfn = boto3.client("cloudformation", region_name=args.region)
        try:
            pools = [
                r["PhysicalResourceId"]
                for page in cfn.get_paginator("list_stack_resources").paginate(StackName=stack)
                for r in page["StackResourceSummaries"]
                if r["ResourceType"] == "AWS::Cognito::UserPool"
            ]
        except ClientError as exc:
            raise CannotCheck(f"list-stack-resources {stack}: {exc}") from exc
        if len(pools) != 1:
            findings.append(f"expected one user pool in {stack}, found {len(pools)}")
            return
        try:
            details = idp.describe_identity_provider(
                UserPoolId=pools[0], ProviderName="AmazonFederate"
            )["IdentityProvider"]["ProviderDetails"]
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "ResourceNotFoundException":
                findings.append(f"pool {pools[0]} has no AmazonFederate provider (Federate sign-in is gone)")
                return
            raise
        if _digest(details.get("client_secret", "")) != _digest(value):
            findings.append("Cognito AmazonFederate holds a different secret than AWSCURRENT")


if __name__ == "__main__":
    sys.exit(main())
