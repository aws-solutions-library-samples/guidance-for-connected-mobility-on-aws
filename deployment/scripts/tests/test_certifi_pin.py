# SPDX-License-Identifier: Apache-2.0
"""certifi pins in the repo's build inputs are outside GHSA-6q48-6c7w-9gw2 (issues/2026-12-16-certifi-emsign-pin/).

certifi before 2026.10.18 bundles the emSign ECC Root CA - G3 root, whose revoked intermediates have compromised
keys; the advisory says upgrade to 2026.10.19 or later.

Scope: every tracked requirements*/constraints* .txt file, and every tracked .py, .sh, .yml/.yaml, .toml,
Dockerfile and Makefile outside issues/, .kiro/ and docs (a pin written inline in a pip call, security review c1 W1).
Any such line that installs `requests==` inline must pin certifi on the same line, since requests would otherwise
resolve it unpinned (the OEM1 requests layer in deployment/stacks/connector_stack.py); the check is per line, so a
second requests-only call in a file that already pins certifi still fails (security review c2). Lock files and
`--hash` lines are not scanned; none exist today.
"""
from __future__ import annotations

import pathlib
import re
import subprocess

_REPO = pathlib.Path(__file__).resolve().parents[3]
_FIXED = (2026, 10, 19)
_REQ_PIN = re.compile(r"^\s*certifi\s*==\s*([0-9]+)\.([0-9]+)\.([0-9]+)\s*(?:#.*)?$", re.IGNORECASE)
_REQ_ANY = re.compile(r"^\s*certifi\b", re.IGNORECASE)
_INLINE_PIN = re.compile(r"""\bcertifi\s*(==|>=|~=|<=|<|>)\s*['"]?([0-9]+)\.([0-9]+)\.([0-9]+)""", re.IGNORECASE)
_INLINE_REQUESTS = re.compile(r"""(^|[\s'"])requests==[0-9]""")
_SELF = pathlib.Path(__file__).resolve()


def _tracked() -> list[str]:
    out = subprocess.run(["git", "ls-files", "-z"], cwd=_REPO, capture_output=True, check=True).stdout
    return [n for n in out.decode().split("\0") if n and not n.startswith((".kiro/", "issues/", "docs/"))]


def _requirement_files() -> list[pathlib.Path]:
    return [_REPO / n for n in _tracked() if re.search(r"(^|/)(requirements[^/]*|constraints[^/]*)\.txt$", n)]


def _code_files() -> list[pathlib.Path]:
    pat = re.compile(r"(\.py|\.sh|\.toml|\.ya?ml|(^|/)Dockerfile[^/]*|(^|/)Makefile)$")
    return [p for p in (_REPO / n for n in _tracked() if pat.search(n)) if p.resolve() != _SELF and p.is_file()]


def test_every_requirements_pin_is_patched() -> None:
    pins, bad = [], []
    for path in _requirement_files():
        for no, line in enumerate(path.read_text().splitlines(), 1):
            if not _REQ_ANY.match(line):
                continue
            m = _REQ_PIN.match(line)
            where = f"{path.relative_to(_REPO)}:{no}: {line.strip()}"
            if not m:
                bad.append(f"{where} (not an exact == pin)")
                continue
            pins.append(where)
            if tuple(int(g) for g in m.groups()) < _FIXED:
                bad.append(f"{where} (inside GHSA-6q48-6c7w-9gw2; need >= 2026.10.19)")
    assert pins, "no certifi pin found: the file walk is broken"
    assert not bad, "\n".join(bad)


def test_every_inline_pin_is_patched_and_exact() -> None:
    found, bad = [], []
    for path in _code_files():
        try:
            text = path.read_text()
        except UnicodeDecodeError:
            continue
        for no, line in enumerate(text.splitlines(), 1):
            for m in _INLINE_PIN.finditer(line):
                where = f"{path.relative_to(_REPO)}:{no}: {line.strip()}"
                found.append(where)
                if m.group(1) != "==":
                    bad.append(f"{where} (not an exact == pin)")
                elif tuple(int(g) for g in m.groups()[1:]) < _FIXED:
                    bad.append(f"{where} (inside GHSA-6q48-6c7w-9gw2; need >= 2026.10.19)")
    assert any("connector_stack.py" in f for f in found), "the OEM1 requests layer's inline pin was not found"
    assert not bad, "\n".join(bad)


def test_inline_requests_installs_pin_certifi() -> None:
    missing = []
    for path in _code_files():
        try:
            text = path.read_text()
        except UnicodeDecodeError:
            continue
        for no, line in enumerate(text.splitlines(), 1):
            if _INLINE_REQUESTS.search(line) and not _INLINE_PIN.search(line):
                missing.append(f"{path.relative_to(_REPO)}:{no}: {line.strip()}")
    assert not missing, "inline `requests==` installs without a certifi pin on the same line:\n" + "\n".join(missing)


# Prompt 384: the OEM1 layer and the OEM1 connector image pin requests' other dependencies as well, so a rebuild
# during the rollout can't pull a release inside the 7-day quarantine (idna 3.22) and keeps urllib3's security fix.
_OEM1_TRANSITIVE = {"idna": "3.21", "urllib3": "2.8.1", "charset-normalizer": "3.5.3"}


def test_oem1_layer_and_image_pin_requests_dependencies() -> None:
    stack = (_REPO / "deployment/stacks/connector_stack.py").read_text()
    reqs = (_REPO / "services/connectors/oem1/requirements.txt").read_text().splitlines()
    pip_lines = [ln for ln in stack.splitlines() if ln.lstrip().startswith('"requests==')]
    assert len(pip_lines) == 1, pip_lines
    for name, ver in _OEM1_TRANSITIVE.items():
        assert f'"{name}=={ver}"' in pip_lines[0], f"layer pip line lacks {name}=={ver}: {pip_lines[0]}"
        pin = re.compile(rf"^\s*{re.escape(name)}\s*==\s*{re.escape(ver)}\s*(?:#.*)?$", re.IGNORECASE)
        assert any(pin.match(ln) for ln in reqs), f"services/connectors/oem1/requirements.txt lacks {name}=={ver}"


# Prompt 424 (review c1 S3): the simulation service image (cms-sim-service; pip install -r requirements.txt) carries
# the same urllib3 security release. cms-fwe-agent installs no Python packages.
_URLLIB3_FIXED = (2, 8, 1)


def test_simulation_image_pins_patched_urllib3() -> None:
    reqs = (_REPO / "services/simulation/requirements.txt").read_text().splitlines()
    pin = re.compile(r"^\s*urllib3\s*==\s*([0-9]+)\.([0-9]+)\.([0-9]+)\s*(?:#.*)?$", re.IGNORECASE)
    found = [pin.match(ln) for ln in reqs if re.match(r"^\s*urllib3\b", ln, re.IGNORECASE)]
    assert len(found) == 1 and found[0], f"services/simulation/requirements.txt: want one exact urllib3 pin, got {found}"
    assert tuple(int(g) for g in found[0].groups()) >= _URLLIB3_FIXED, found[0].group(0)
