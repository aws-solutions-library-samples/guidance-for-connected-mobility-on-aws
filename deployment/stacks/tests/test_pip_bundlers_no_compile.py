# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Every pip bundler under stacks/ passes ``--no-compile``.

Without it pip writes ``.pyc`` files that embed timestamps, so the bundled asset hashes differently on every synth
and each deploy re-uploads and updates the Lambda for no change.
"""
from __future__ import annotations

import ast
from pathlib import Path

_STACKS = Path(__file__).resolve().parents[1]


def _pip_install_lists() -> list[tuple[str, int, list[str]]]:
    found = []
    for path in sorted(_STACKS.glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(), filename=str(path))):
            if not isinstance(node, ast.List):
                continue
            strs = [e.value for e in node.elts if isinstance(e, ast.Constant) and isinstance(e.value, str)]
            if "pip" in strs and "install" in strs:
                found.append((path.name, node.lineno, strs))
    return found


def test_every_pip_install_argv_has_no_compile():
    lists = _pip_install_lists()
    # 8 bundlers at the time of writing; a scan that finds none must not pass.
    assert len(lists) >= 8, [(f, n) for f, n, _ in lists]
    missing = [f"{f}:{n}" for f, n, strs in lists if "--no-compile" not in strs]
    assert not missing, missing
