# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""``X | Y`` annotations need ``from __future__ import annotations`` (review p464 G2 a2 cycle 1).

``tools/platform_context.py`` and the guards run under a system ``python3``, which is 3.9 on Amazon Linux 2023.
Python 3.9 evaluates annotations at definition time, so ``str | None`` raises ``TypeError`` on import unless the
module has the future import.
"""
import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
FILES = sorted([*ROOT.glob("python/cms_platform/*.py"), *ROOT.glob("python/cms_platform_runtime/*.py"),
                *ROOT.glob("tools/*.py")])


def _annotations(tree):
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            args = node.args
            for arg in [*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg]:
                if arg is not None and arg.annotation is not None:
                    yield arg.annotation
            if node.returns is not None:
                yield node.returns
        elif isinstance(node, ast.AnnAssign):
            yield node.annotation


def _has_bitor(tree) -> bool:
    return any(isinstance(sub, ast.BinOp) and isinstance(sub.op, ast.BitOr)
               for annotation in _annotations(tree) for sub in ast.walk(annotation))


def _has_future(tree) -> bool:
    return any(isinstance(node, ast.ImportFrom) and node.module == "__future__"
               and any(alias.name == "annotations" for alias in node.names) for node in tree.body)


def test_the_file_list_covers_the_tool_and_its_imports():
    names = {path.relative_to(ROOT).as_posix() for path in FILES}
    assert {"tools/platform_context.py", "python/cms_platform/contract.py", "python/cms_platform/errors.py"} <= names


@pytest.mark.parametrize("path", FILES, ids=lambda p: p.relative_to(ROOT).as_posix())
def test_bitor_annotation_has_the_future_import(path):
    tree = ast.parse(path.read_text())
    if _has_bitor(tree):
        assert _has_future(tree), f"{path} uses X | Y in an annotation without from __future__ import annotations"


def test_the_check_sees_a_bitor_annotation():
    assert _has_bitor(ast.parse("def f(x: str | None = None) -> int: ..."))
    assert not _has_future(ast.parse("def f(x: str | None = None) -> int: ..."))
    assert _has_future(ast.parse('"""doc"""\nfrom __future__ import annotations\n'))
