#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Write and check the platform-context file (spec 2026-12-17-platform-core-modules, D7).

Subcommands:

    write --stage S --region R --out-dir D [--profile P]
        Read every synth-time core key and declared extension key with ``aws ssm get-parameter`` and write
        ``D/platform-context.<S>.<R>.json``. ``ParameterNotFound`` means absent (null). Any other answer refuses
        and writes nothing.
    check-mode --context-file F --deployed-mode {on,off} --stage S --region R [--profile P] [--module]
        Post-deploy check of the segments mode. Core (default) fails on a mismatch with the file or on a ready key
        without its table keys, and warns when current SSM differs. ``--module`` only warns.
    refuse-test-templates --cdk-out D
        Refuse any ``*.template.json`` under D carrying ``cms:platformContext: test`` metadata.

Exit codes: 0 ok, 1 refused or failed, 2 usage error. Messages go to stderr. The only AWS access is the
``aws`` CLI, called through one runner function that tests replace.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import types
from datetime import datetime, timezone
from pathlib import Path

# Runs before any deploy, often with a system python3 that has no aws-cdk-lib. ``cms_platform/__init__.py`` imports
# aws-cdk-lib, so register the package without running it and load only the stdlib modules this tool needs. If the
# real package is already imported (tests), that one is used.
_PACKAGE_DIR = Path(__file__).resolve().parents[1] / "python" / "cms_platform"
if "cms_platform" not in sys.modules:
    _package = types.ModuleType("cms_platform")
    _package.__path__ = [str(_PACKAGE_DIR)]
    sys.modules["cms_platform"] = _package

from cms_platform import contract as contract_mod  # noqa: E402
from cms_platform.errors import PlatformContextError  # noqa: E402

# Same values as cms_platform.platform (which imports aws-cdk-lib); test_platform_context_tool pins them equal.
TEST_METADATA_KEY = "cms:platformContext"
TEST_METADATA_VALUE = "test"


def context_file_path(context_dir, stage: str, region: str) -> Path:
    """``<context_dir>/platform-context.<stage>.<region>.json``, as ``cms_platform.context_file_path``."""
    return Path(context_dir) / f"platform-context.{stage}.{region}.json"

SEGMENTS_READY = "modules/sdv/segments/ready"
MODULE_WARNING = "core still runs SEGMENTS=off; redeploy core after the evaluator's first full pass"


class ReadError(Exception):
    """An SSM answer that is neither a value nor ParameterNotFound."""


def default_runner(args: list[str]) -> tuple[int, str, str]:
    """Run ``aws`` with ``args``; return (exit code, stdout, stderr)."""
    try:
        res = subprocess.run(["aws", *args], capture_output=True, text=True, check=False)
    except OSError as exc:
        raise ReadError(f"cannot run aws: {exc}") from exc
    return res.returncode, res.stdout, res.stderr


def declared_keys(contract: dict) -> list[str]:
    """Every key name the reader requires the file to list (synth-time core keys and extension keys)."""
    names = {k["name"] for k in contract["synthTimeCoreKeys"]}
    for spec in contract["extensionKeys"]:
        names.add(spec["name"])
        names.update(spec.get("requires", []))
        if spec.get("readyValueEquals"):
            names.add(spec["readyValueEquals"])
    return sorted(names)


def parameter_name(contract: dict, stage: str, key: str) -> str:
    return contract["ssmRoot"].format(stage=stage) + key


def read_key(runner, name: str, region: str, profile: str | None):
    """The parameter's value (str or list of str), or None for ParameterNotFound. Raises ReadError otherwise."""
    args = ["ssm", "get-parameter", "--name", name, "--region", region]
    if profile:
        args += ["--profile", profile]
    args += ["--output", "json"]
    try:
        code, out, err = runner(args)
    except OSError as exc:
        raise ReadError(f"cannot run aws: {exc}") from exc
    if code != 0:
        if "ParameterNotFound" in (err or ""):
            return None
        raise ReadError((err or "").strip() or f"aws exited {code}")
    try:
        param = json.loads(out)["Parameter"]
        value, kind = param["Value"], param.get("Type", "String")
    except (ValueError, KeyError, TypeError) as exc:
        raise ReadError(f"unexpected answer from aws: {exc}") from exc
    if not isinstance(value, str):
        raise ReadError("unexpected answer from aws: Value is not a string")
    return value.split(",") if kind == "StringList" else value


def read_all(runner, contract: dict, stage: str, region: str, profile: str | None) -> dict:
    keys = {}
    for key in declared_keys(contract):
        try:
            keys[key] = read_key(runner, parameter_name(contract, stage, key), region, profile)
        except ReadError as exc:
            raise ReadError(f"{parameter_name(contract, stage, key)}: {exc}") from exc
    return keys


def ready_spec(contract: dict) -> dict:
    for spec in contract["extensionKeys"]:
        if spec["name"] == SEGMENTS_READY:
            return spec
    raise PlatformContextError(f"the contract declares no {SEGMENTS_READY}")


def segments_mode(keys: dict, spec: dict) -> str:
    """D7 ready rule: ready key and its table keys present, and ready value equals the named table key."""
    value = keys.get(spec["name"])
    if value is None:
        return "off"
    if any(keys.get(required) is None for required in spec.get("requires", [])):
        return "off"
    expected = spec.get("readyValueEquals")
    if expected is not None and keys.get(expected) != value:
        return "off"
    return "on"


def ready_without_tables(keys: dict, spec: dict) -> list[str]:
    if keys.get(spec["name"]) is None:
        return []
    return [r for r in spec.get("requires", []) if keys.get(r) is None]


def cmd_write(args, runner, contract) -> int:
    try:
        keys = read_all(runner, contract, args.stage, args.region, args.profile)
    except ReadError as exc:
        print(f"refused: {exc}; no file written", file=sys.stderr)
        return 1
    body = {
        "stage": args.stage,
        "region": args.region,
        "contractVersion": contract["contractVersion"],
        "readAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "keys": keys,
    }
    target = context_file_path(args.out_dir, args.stage, args.region)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=".platform-context.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as fh:
            json.dump(body, fh, indent=2, sort_keys=True)
            fh.write("\n")
        os.replace(tmp, target)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    print(f"wrote {target}", file=sys.stderr)
    return 0


def cmd_check_mode(args, runner, contract) -> int:
    spec = ready_spec(contract)
    try:
        body = json.loads(Path(args.context_file).read_text())
        file_keys = body["keys"]
        if not isinstance(file_keys, dict):
            raise TypeError("keys is not an object")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"failed: cannot read context file {args.context_file}: {exc}", file=sys.stderr)
        return 1
    failures, warnings = [], []
    report = warnings if args.module else failures
    file_mode = segments_mode(file_keys, spec)
    if file_mode != args.deployed_mode:
        report.append(f"deployed SEGMENTS={args.deployed_mode} but {args.context_file} gives SEGMENTS={file_mode}")
    missing = ready_without_tables(file_keys, spec)
    if missing:
        ready_name = parameter_name(contract, args.stage, spec["name"])
        report.append(f"{ready_name} is set but {missing} are absent; fix: "
                      f"aws ssm delete-parameter --name {ready_name} --region {args.region}")
    try:
        current = read_all(runner, contract, args.stage, args.region, args.profile)
    except ReadError as exc:
        print(f"failed: {exc}", file=sys.stderr)
        return 1
    current_mode = segments_mode(current, spec)
    if current_mode != args.deployed_mode:
        warnings.append(f"deployed SEGMENTS={args.deployed_mode} but current SSM gives SEGMENTS={current_mode}; "
                        "redeploy core")
    suffix = f" ({MODULE_WARNING})" if args.module else ""
    for line in warnings:
        print(f"warning: {line}{suffix}", file=sys.stderr)
    for line in failures:
        print(f"failed: {line}", file=sys.stderr)
    if failures:
        return 1
    if not warnings:
        print(f"segments mode {args.deployed_mode} matches the context file and current SSM", file=sys.stderr)
    return 0


def _carries_test_marker(metadata) -> bool:
    return isinstance(metadata, dict) and metadata.get(TEST_METADATA_KEY) == TEST_METADATA_VALUE


def cmd_refuse_test_templates(args, runner, contract) -> int:
    root = Path(args.cdk_out)
    templates = sorted(root.rglob("*.template.json")) if root.is_dir() else []
    if not templates:
        print(f"refused: no *.template.json under {root}", file=sys.stderr)
        return 1
    marked = []
    for path in templates:
        try:
            template = json.loads(path.read_text())
        except (OSError, ValueError) as exc:
            print(f"refused: cannot read {path}: {exc}", file=sys.stderr)
            return 1
        resources = template.get("Resources") if isinstance(template, dict) else None
        if _carries_test_marker(template.get("Metadata")) or (
                isinstance(resources, dict)
                and any(_carries_test_marker(r.get("Metadata")) for r in resources.values() if isinstance(r, dict))):
            marked.append(path)
    if marked:
        for path in marked:
            print(f"refused: {path} was built with extension_context ({TEST_METADATA_KEY}: {TEST_METADATA_VALUE})",
                  file=sys.stderr)
        return 1
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="platform_context.py", description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    write = sub.add_parser("write")
    write.add_argument("--stage", required=True)
    write.add_argument("--region", required=True)
    write.add_argument("--out-dir", required=True)
    write.add_argument("--profile")
    check = sub.add_parser("check-mode")
    check.add_argument("--context-file", required=True)
    check.add_argument("--deployed-mode", required=True, choices=["on", "off"])
    check.add_argument("--stage", required=True)
    check.add_argument("--region", required=True)
    check.add_argument("--profile")
    check.add_argument("--module", action="store_true")
    refuse = sub.add_parser("refuse-test-templates")
    refuse.add_argument("--cdk-out", required=True)
    return parser


COMMANDS = {"write": cmd_write, "check-mode": cmd_check_mode, "refuse-test-templates": cmd_refuse_test_templates}


def main(argv: list[str] | None = None, runner=default_runner) -> int:
    try:
        args = build_parser().parse_args(argv)
    except SystemExit as exc:
        return 0 if exc.code == 0 else 2
    try:
        contract = contract_mod.load_contract()
        if args.command != "refuse-test-templates":
            contract_mod.check_contract_version(contract)
            contract_mod.check_segment(args.stage, "stage")
        return COMMANDS[args.command](args, runner, contract)
    except PlatformContextError as exc:
        print(f"usage: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
