#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Fail when the served runtimeConfig.json lacks a key the generator writes for the stage.

From 2026-10-13 to 2026-10-17 the public CMS site served the ``cms-<stage>-ui`` stack's own
copy of runtimeConfig.json, which has no ``vsaApiEndpoint``, ``dmsUiOrigin`` or
``dmsApiEndpoint``, so web chat failed and DMS links vanished for four days. Nothing noticed:
that copy reports ``_unresolved_endpoints: []``
(issues/2026-10-17-ui-deploy-skipped-runtime-config-refresh/,
issues/2026-10-22-served-runtime-config-guard/).

What it does, read-only:

1. Resolves which optional inputs are set for the stage, the way the
   ``regenerate-runtime-config`` recipe does: each sibling stack in
   ``build_runtime_config.OPTIONAL_INPUTS`` counts when it exists; ``DMS_API_ENDPOINT`` and
   ``DMS_UI_CALLBACK_ORIGIN`` count when the environment or ``config/<stage>.env`` gives
   them a value.
2. Asks ``build_runtime_config.expected_shape()`` for the document the generator writes
   with those inputs. The key list lives only there.
3. Waits until the distribution has no invalidation in progress, then GETs
   ``/runtimeConfig.json`` with ``Cache-Control: no-cache``.
4. Fails when an expected key is missing or empty, ``_unresolved_endpoints`` is not empty,
   or ``bedrockAgent`` is present (only the stack's copy carries it).

Not applicable (says why, exits 0) in two cases, rather than fail every deploy there:
``COGNITO_DOMAIN`` resolves empty for the stage, so the recipe refuses to run and there is
no generator output to compare against; or ``cms-<stage>-ui`` doesn't exist yet, so nothing
is served (a wired target may run before ``make phase1``). ``--require-ui-stack``
(passed by phase1 and ui-quick-deploy) makes a missing ui stack exit 2 instead.

Exit codes: 0 complete (or not applicable), 1 incomplete, 2 could not evaluate.

Usage (from ``deployment/``)::

    .venv/bin/python scripts/verify_served_runtime_config.py --stage staging --region us-west-2
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import build_runtime_config  # noqa: E402
import readonly_guard  # noqa: E402

EXIT_OK = 0
EXIT_INCOMPLETE = 1
EXIT_UNEVALUATED = 2

DEFAULT_TIMEOUT_S = 900
DEFAULT_INTERVAL_S = 10
FETCH_TIMEOUT_S = 20


class CannotEvaluate(Exception):
    """The check could not reach a verdict (AWS read failed, fetch failed, timed out)."""


class NotApplicable(Exception):
    """The stage serves no generator output yet, so there is nothing to check."""


# ── Inputs ────────────────────────────────────────────────────────────────────

def read_setting(name, stage, environ, config_dir):
    """The recipe's resolution: the environment, else the first ``NAME=`` line of
    ``config/<stage>.env`` (``sed -n 's/^NAME=//p' ... | head -1``), value verbatim."""
    value = environ.get(name, "")
    if value:
        return value
    try:
        lines = (Path(config_dir) / f"{stage}.env").read_text().splitlines()
    except FileNotFoundError:
        return ""
    prefix = f"{name}="
    for line in lines:
        if line.startswith(prefix):
            return line[len(prefix):]
    return ""


def cognito_domain(stage, environ, config_dir):
    """The ``COG_DOMAIN`` resolution in the Makefile's ``regenerate-runtime-config``: environment, else the stage
    file, each trimmed of leading and trailing whitespace."""
    return environ.get("COGNITO_DOMAIN", "").strip() or read_setting(
        "COGNITO_DOMAIN", stage, {}, config_dir).strip()


def setting_is_set(env_name, stage, environ, config_dir):
    value = read_setting(env_name, stage, environ, config_dir)
    if env_name == "DMS_UI_CALLBACK_ORIGIN" and value.endswith("/"):
        value = value[:-1]  # the recipe's ${DMS_UI_ORIGIN%/}
    return value != ""


def describe_stack(cloudformation, name):
    """The stack, or None when CloudFormation says it does not exist."""
    try:
        resp = cloudformation.describe_stacks(StackName=name)
    except Exception as exc:  # botocore ClientError, without importing botocore here
        error = getattr(exc, "response", {}).get("Error", {})
        if error.get("Code") == "ValidationError" and "does not exist" in error.get("Message", ""):
            return None
        raise CannotEvaluate(f"describe-stacks {name} failed: {exc}") from exc
    stacks = resp.get("Stacks") or []
    return stacks[0] if stacks else None


def stack_exists(cloudformation, name):
    return describe_stack(cloudformation, name) is not None


def set_optional_inputs(stage, environ, config_dir, cloudformation):
    """Names in OPTIONAL_INPUTS that are set for the stage."""
    found = set()
    for name, (kind, ref) in build_runtime_config.OPTIONAL_INPUTS.items():
        if kind == "stack":
            is_set = stack_exists(cloudformation, ref.format(stage=stage))
        elif kind == "setting":
            is_set = setting_is_set(ref, stage, environ, config_dir)
        elif kind == "sign_in":
            try:
                resolved = build_runtime_config.resolve_sign_in(environ, str(Path(config_dir) / f"{stage}.env"))
            except ValueError as exc:
                raise CannotEvaluate(f"{ref}: {exc}") from exc
            is_set = bool(resolved["UI_IDP"])
        else:
            raise CannotEvaluate(f"OPTIONAL_INPUTS[{name!r}] has unknown kind {kind!r}")
        if is_set:
            found.add(name)
    return found


# ── The deployed site ─────────────────────────────────────────────────────────

def ui_stack_site(cloudformation, stage, *, require_stack=False):
    """(base URL users load, CloudFront distribution id) from ``cms-<stage>-ui``.

    When the stack doesn't exist: NotApplicable, because a wired target may run
    before ``make phase1`` and
    nothing is served yet that could be incomplete. With ``require_stack`` (phase1 and
    ui-quick-deploy, which just deployed it) a missing stack means this check is reading
    another region or account than the deploy did: CannotEvaluate.
    """
    name = f"cms-{stage}-ui"
    stack = describe_stack(cloudformation, name)
    if stack is None and require_stack:
        raise CannotEvaluate(f"stack {name} does not exist, though this target just deployed it: "
                             f"check AWS_REGION and AWS_PROFILE match the deploy's")
    if stack is None:
        raise NotApplicable(f"stack {name} does not exist yet, so nothing is served")
    try:
        outputs = {o["OutputKey"]: o["OutputValue"] for o in stack.get("Outputs", [])}
        distributions = []
        for page in cloudformation.get_paginator("list_stack_resources").paginate(StackName=name):
            distributions += [r["PhysicalResourceId"] for r in page["StackResourceSummaries"]
                              if r["ResourceType"] == "AWS::CloudFront::Distribution"]
    except Exception as exc:
        raise CannotEvaluate(f"reading stack {name} failed: {exc}") from exc
    if len(distributions) != 1:
        raise CannotEvaluate(f"stack {name} has {len(distributions)} CloudFront distributions, expected 1")
    base = outputs.get("CustomDomainURL") or outputs.get("CloudFrontURL")
    if not base:
        raise CannotEvaluate(f"stack {name} has neither a CustomDomainURL nor a CloudFrontURL output")
    return base, distributions[0]


def wait_for_invalidations(cloudfront, distribution_id, *, timeout, interval, sleep, clock):
    """Return once no invalidation on the distribution is in progress."""
    deadline = clock() + timeout
    while True:
        pending = []
        for page in cloudfront.get_paginator("list_invalidations").paginate(DistributionId=distribution_id):
            pending += [item["Id"] for item in page["InvalidationList"].get("Items", [])
                        if item["Status"] != "Completed"]
        if not pending:
            return
        if clock() >= deadline:
            raise CannotEvaluate(
                f"CloudFront invalidation(s) {', '.join(pending)} still in progress after {timeout:.0f}s")
        print(f"  waiting for CloudFront invalidation(s) {', '.join(pending)} to complete ...", flush=True)
        sleep(interval)


def runtime_config_url(base):
    parts = urllib.parse.urlsplit(base)
    if parts.scheme != "https" or not parts.netloc:
        raise CannotEvaluate(f"refusing to fetch from {base!r}: not an https URL")
    return f"https://{parts.netloc}/runtimeConfig.json"


def fetch(url):
    """GET ``url`` past any cache in front of it. Returns the body."""
    request = urllib.request.Request(url, headers={
        "Cache-Control": "no-cache",
        "User-Agent": "cms-verify-served-runtime-config",
    })
    try:
        with urllib.request.urlopen(request, timeout=FETCH_TIMEOUT_S) as resp:  # nosec B310 (https only)
            return resp.read()
    except urllib.error.HTTPError as exc:
        raise CannotEvaluate(f"GET {url} answered HTTP {exc.code}") from exc
    except (urllib.error.URLError, OSError) as exc:
        raise CannotEvaluate(f"GET {url} failed: {exc}") from exc


# ── The verdict ───────────────────────────────────────────────────────────────

def _filled(value):
    """A non-empty string. ``None`` is what ``aws ... --output text`` prints for an output a
    stack doesn't have, so a served "None" is a lookup that found nothing."""
    return isinstance(value, str) and value.strip() not in ("", "None")


def check(served, shape):
    """Problems with ``served`` against the generator's ``shape``; empty when complete."""
    if not isinstance(served, dict):
        return ["the served file is not a JSON object"]
    problems = []

    def walk(want_obj, got_obj, path):
        for key, want in want_obj.items():
            here = f"{path}.{key}" if path else key
            if key not in got_obj:
                problems.append(f"missing {here}")
                continue
            got = got_obj[key]
            if isinstance(want, dict):
                if isinstance(got, dict):
                    walk(want, got, here)
                else:
                    problems.append(f"{here} is not an object")
            elif isinstance(want, str) and want and not _filled(got):
                problems.append(f"empty {here}")

    walk(shape, served, "")
    if "_unresolved_endpoints" in served:
        unresolved = served["_unresolved_endpoints"]
        if not isinstance(unresolved, list) or unresolved:
            problems.append(f"_unresolved_endpoints is {unresolved!r}, expected []")
    if "bedrockAgent" in served:
        problems.append("bedrockAgent is present: this is the cms-<stage>-ui stack's own copy, "
                        "not the one regenerate-runtime-config writes")
    return problems


def _session(environ, region):
    import boto3  # deferred so the module imports without boto3 for read-only helpers

    return boto3.Session(profile_name=environ.get("AWS_PROFILE") or None, region_name=region)


def main(argv=None, *, clients=None, fetch_url=fetch, sleep=time.sleep, clock=time.monotonic,
         environ=None):
    environ = os.environ if environ is None else environ
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--stage", required=True)
    parser.add_argument("--region", default=environ.get("AWS_REGION") or environ.get("AWS_DEFAULT_REGION"))
    parser.add_argument("--config-dir", default=str(_HERE.parent / "config"),
                        help="where <stage>.env lives (default: deployment/config)")
    parser.add_argument("--url", help="site base URL (default: the ui stack's CustomDomainURL, else CloudFrontURL)")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_S,
                        help="seconds to wait for in-progress invalidations")
    parser.add_argument("--interval", type=float, default=DEFAULT_INTERVAL_S)
    parser.add_argument("--require-ui-stack", action="store_true",
                        help="a missing cms-<stage>-ui is an error, not 'not applicable' "
                             "(for targets that just deployed it)")
    args = parser.parse_args(argv)
    readonly_guard.install_process_guard()

    stage = args.stage
    print(f"🔎 Checking the served runtimeConfig.json for stage {stage}")
    if not cognito_domain(stage, environ, args.config_dir):
        print(f"ℹ  Not applicable: COGNITO_DOMAIN is unset for stage {stage}, so "
              f"regenerate-runtime-config refuses to run and there is no generator output to "
              f"check against. Set it in config/{stage}.env to enable this check.")
        return EXIT_OK
    try:
        if clients is None:
            session = _session(environ, args.region)
            cloudformation = session.client("cloudformation")
            cloudfront = session.client("cloudfront")
        else:
            cloudformation, cloudfront = clients["cloudformation"], clients["cloudfront"]
        base, distribution_id = ui_stack_site(cloudformation, stage, require_stack=args.require_ui_stack)
        set_optional = set_optional_inputs(stage, environ, args.config_dir, cloudformation)
        shape = build_runtime_config.expected_shape(set_optional)
        url = runtime_config_url(args.url or base)
        wait_for_invalidations(cloudfront, distribution_id, timeout=args.timeout,
                               interval=args.interval, sleep=sleep, clock=clock)
        body = fetch_url(url)
    except NotApplicable as exc:
        print(f"ℹ  Not applicable: {exc}.")
        return EXIT_OK
    except CannotEvaluate as exc:
        print(f"❌ Could not check the served runtimeConfig.json: {exc}", file=sys.stderr)
        return EXIT_UNEVALUATED
    except Exception as exc:  # e.g. no credentials, profile not found
        print(f"❌ Could not check the served runtimeConfig.json: {type(exc).__name__}: {exc}",
              file=sys.stderr)
        return EXIT_UNEVALUATED

    try:
        served = json.loads(body)
    except ValueError:
        problems = ["the served file is not JSON (a missing object is answered with the app's "
                    "index.html)"]
    else:
        problems = check(served, shape)
    unset = sorted(set(build_runtime_config.OPTIONAL_INPUTS) - set_optional)
    if problems:
        print(f"❌ {url} is incomplete:", file=sys.stderr)
        for problem in problems:
            print(f"   - {problem}", file=sys.stderr)
        print(f"   Fix: make regenerate-runtime-config DEPLOYMENT_STAGE={stage}, then "
              f"make verify-served-runtime-config DEPLOYMENT_STAGE={stage}", file=sys.stderr)
        return EXIT_INCOMPLETE
    print(f"✅ {url} has every key the generator writes for {stage}"
          f" (optional inputs unset: {', '.join(unset) or 'none'})")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
