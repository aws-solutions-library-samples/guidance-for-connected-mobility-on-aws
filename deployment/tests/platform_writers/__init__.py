# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Synthesize each core writer stack alone for the platform contract test (G3 T1).

Each module in ``MODULES`` has ``BUILDERS``, mapping a writer short name (the contract's ``writer`` or
``interimWriter``) to ``fn(stage) -> template dict``. Each builder constructs the real stack class with fakes for
its cross-stack inputs; it never builds a stand-in stack that calls ``write_platform_keys`` itself.
"""
from __future__ import annotations

import functools
import sys
from pathlib import Path

DEPLOYMENT = Path(__file__).resolve().parents[2]
if str(DEPLOYMENT) not in sys.path:
    sys.path.insert(0, str(DEPLOYMENT))


MODULES = ("ui_writers", "data_writers", "runtime_writers")


@functools.lru_cache(maxsize=None)
def build_all(stage: str) -> dict:
    import importlib

    builders: dict = {}
    for module_name in MODULES:
        module = importlib.import_module(f"{__name__}.{module_name}")
        overlap = set(builders) & set(module.BUILDERS)
        if overlap:
            raise AssertionError(f"two builders for writers {sorted(overlap)}")
        builders.update(module.BUILDERS)
    return {writer: build(stage) for writer, build in builders.items()}
