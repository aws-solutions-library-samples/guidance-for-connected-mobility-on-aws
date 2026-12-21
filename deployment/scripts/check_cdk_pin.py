#!/usr/bin/env python3
"""Refuse a CDK deploy or diff from a venv whose CDK packages differ from deployment/requirements.txt.

deployment/requirements.txt is the one place the CDK version is set. A venv built earlier, or from another file,
synthesizes different templates: on 2026-12-15 a `make diff-ota` from a venv on aws-cdk-lib 2.257.0 showed the CDK
provider Lambdas going nodejs24.x -> nodejs22.x against a stack deployed from 2.272.0 (prompt 357, Q1).

The Makefile runs this with deployment/.venv/bin/python before any CDK deploy or diff goal (see "CDK pin guard"
there). It checks the interpreter it runs under, so run it with the venv you deploy from:

    deployment/.venv/bin/python deployment/scripts/check_cdk_pin.py [--requirements deployment/requirements.txt]

It also checks (prompt 370, p368 security follow-on S3):
- every entry of each constraints file requirements.txt names with `-c` (deployment/constraints.txt: the CDK packages'
  transitive dependencies) is ==-pinned and installed at that version;
- the `cdk` CLI on PATH prints exactly the version in cdk-cli-version.txt (beside requirements.txt).

Exit 0: all of the above hold.
Exit 1: a mismatch, a package not installed, a package in CHECKED or a constraint not ==-pinned, a missing
requirements, constraints or CLI version file, or a `cdk` that is missing or prints another version.
Override (the Makefile's, not this script's): CDK_PIN_ALLOW_MISMATCH=1.
"""
from __future__ import annotations

import argparse
import importlib.metadata
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

# Packages whose version changes the synthesized templates. Names are compared PEP 503-normalized.
CHECKED = ("aws-cdk-lib", "aws-cdk.aws-kinesisanalytics-flink-alpha", "constructs")

_CONSTRAINTS_RE = re.compile(r"^\s*(?:-c|--constraint)(?:\s+|=)(\S+)\s*$")
_CLI_VERSION_RE = re.compile(r"\b(\d+\.\d+\.\d+)\b")
CLI_TIMEOUT_S = 60

_REQ_RE = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*(\[[^\]]*\])?\s*([<>=!~]=?=?)?\s*([^\s;#]*)")


def _norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def read_pins(text: str) -> dict[str, tuple[str, str]]:
    """Return {normalized name: (operator, version)} for each requirement line naming a package."""
    pins: dict[str, tuple[str, str]] = {}
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line or line.startswith("-"):
            continue
        m = _REQ_RE.match(line)
        if not m:
            continue
        pins[_norm(m.group(1))] = (m.group(3) or "", m.group(4) or "")
    return pins


def constraint_files(text: str, base: Path) -> list[Path]:
    """Paths of the constraints files a requirements file names with -c/--constraint, relative to its folder."""
    out = []
    for raw in text.splitlines():
        m = _CONSTRAINTS_RE.match(raw.split("#", 1)[0])
        if m:
            out.append((base / m.group(1)).resolve())
    return out


def check_constraints(pins: dict[str, tuple[str, str]], installed, source: str) -> list[str]:
    """One problem line per constraint that is not ==-pinned or not installed at its pin."""
    problems = []
    for name, (op, want) in sorted(pins.items()):
        if not want or op != "==":
            problems.append(f"{name}: {source} must pin it with == (found {op + want or 'no version'})")
            continue
        try:
            have = installed(name)
        except importlib.metadata.PackageNotFoundError:
            problems.append(f"{name}: constrained to {want} in {source}, not installed in {sys.prefix}")
            continue
        if want != have:
            problems.append(f"{name}: constrained to {want} in {source}, installed {have} in {sys.prefix}")
    return problems


def read_cli_pin(text: str) -> str:
    """The first non-comment, non-blank line of cdk-cli-version.txt ("" if none)."""
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if line:
            return line
    return ""


def check_cli(want: str, cdk: str) -> list[str]:
    """One problem line if `cdk --version` is missing, fails, or prints a version other than ``want``."""
    if not want:
        return ["cdk CLI: cdk-cli-version.txt names no version"]
    # The recipes' cdk is the shim deployment/scripts/cdk, which runs $CDK_REAL_BIN when that is set; check that
    # binary then, or the guard would pass on one CLI while the deploy runs another (security review c1).
    real = os.environ.get("CDK_REAL_BIN", "")
    if cdk == "cdk" and real:
        cdk = real
    exe = shutil.which(cdk)
    if exe is None:
        return [f"cdk CLI: pinned {want}, `{cdk}` not found on PATH (npm install -g aws-cdk@{want})"]
    try:
        p = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=CLI_TIMEOUT_S)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return [f"cdk CLI: pinned {want}, `{exe} --version` failed ({type(exc).__name__})"]
    m = _CLI_VERSION_RE.search(p.stdout or "")
    if p.returncode != 0 or m is None:
        return [f"cdk CLI: pinned {want}, `{exe} --version` exited {p.returncode} with no version"]
    if m.group(1) != want:
        return [f"cdk CLI: pinned {want}, `{exe}` is {m.group(1)} (npm install -g aws-cdk@{want})"]
    return []


def check(pins: dict[str, tuple[str, str]], installed) -> list[str]:
    """Return one problem line per package in CHECKED that is not ==-pinned and installed at the pin."""
    problems = []
    for name in CHECKED:
        op, want = pins.get(_norm(name), ("", ""))
        if op != "==" or not want:
            problems.append(f"{name}: requirements.txt must pin it with == (found {op + want or 'no entry'})")
            continue
        try:
            have = installed(name)
        except importlib.metadata.PackageNotFoundError:
            problems.append(f"{name}: pinned {want}, not installed in {sys.prefix}")
            continue
        if have != want:
            problems.append(f"{name}: pinned {want}, installed {have} in {sys.prefix}")
    return problems


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    ap.add_argument("--requirements", default=str(Path(__file__).resolve().parents[1] / "requirements.txt"))
    ap.add_argument("--cli-version-file", default=None,
                    help="default: cdk-cli-version.txt beside the requirements file")
    ap.add_argument("--cdk", default="cdk", help="the CDK CLI to check (default: cdk on PATH, as the Makefile runs)")
    args = ap.parse_args(argv)
    req = Path(args.requirements)
    if not req.is_file():
        print(f"❌ CDK pin check: {req} not found", file=sys.stderr)
        return 1
    text = req.read_text()
    problems = check(read_pins(text), importlib.metadata.version)
    for cfile in constraint_files(text, req.resolve().parent):
        if not cfile.is_file():
            problems.append(f"constraints: {cfile} (named in {req.name}) not found")
            continue
        problems += check_constraints(read_pins(cfile.read_text()), importlib.metadata.version, cfile.name)
    cli_file = Path(args.cli_version_file) if args.cli_version_file else req.resolve().parent / "cdk-cli-version.txt"
    if not cli_file.is_file():
        problems.append(f"cdk CLI: {cli_file} not found")
    else:
        problems += check_cli(read_cli_pin(cli_file.read_text()), args.cdk)
    if problems:
        print("❌ CDK pin check: this venv or the cdk CLI does not match " + str(req) + ":", file=sys.stderr)
        for p in problems:
            print("   - " + p, file=sys.stderr)
        print("   Fix: .venv/bin/pip install -r requirements.txt  (from deployment/); for the CLI:"
              " npm install -g aws-cdk@<cdk-cli-version.txt>", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
