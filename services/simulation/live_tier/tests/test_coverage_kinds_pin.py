# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Pin test for the CMS copy of KINDS_BY_SOURCE.

Task 3.1 created the CMS copy at
``deployment/scripts/_lib/record_coverage.py`` (the red-phase xfail is removed).
This test asserts that the constant's canonical JSON
serialisation is byte-identical to the ADP pin established in F1.2.

Canonical JSON  : {"agent":["faults"],"backfill":["driving"],"live":["charging","driving","faults"]}
SHA-256         : a8bcd9dfa0defdcbc20b05e528575c524f285730d66455d6c0a5863aba52641f

ADP counterpart : test_kinds_by_source_byte_pin in
                  platform-foundation/source/lib/tests/test_record_coverage.py
                  (F1.2, cms-adp-convergence-stage2)

Spec reference  : spec.md D4 — "vendored and byte-pinned in both repos"
                  tasks.md 3.1 — "byte-identical to the ADP copy, pinned by
                  digest in both repos (the DMS/CMS renderer-parity pattern)"
Implementing task: cms-adp-convergence-stage2 task 3.1

Mutation guard  : changing one character of the CMS constant — e.g.
                  'faults' → 'fault' — changes the canonical digest and fails
                  test_cms_kinds_by_source_pin.
"""
from __future__ import annotations

import hashlib
import importlib.util as _importlib_util
import json
import os
import sys

import pytest

# ── Path resolution ───────────────────────────────────────────────────────────

_HERE = os.path.dirname(os.path.abspath(__file__))
# services/simulation/live_tier/tests/ → services/simulation/live_tier/
_LIVE_TIER_DIR = os.path.dirname(_HERE)
# → services/simulation/
_SIM_DIR = os.path.dirname(_LIVE_TIER_DIR)
# → services/
_SERVICES_DIR = os.path.dirname(_SIM_DIR)
# → <repo root>
_CMS_ROOT = os.path.dirname(_SERVICES_DIR)

# CMS record-coverage helper created by task 3.1.
_RECORD_COVERAGE_PATH = os.path.join(
    _CMS_ROOT, "deployment", "scripts", "_lib", "record_coverage.py"
)

# ── Pinned constants ──────────────────────────────────────────────────────────

_IMPLEMENTING_TASK = "cms-adp-convergence-stage2 task 3.1"

# Canonical serialisation of KINDS_BY_SOURCE — sorted keys, sorted list values,
# no spaces.  Must equal the ADP pin in test_record_coverage.py (F1.2).
# Any change to the constant — source or structure — changes this digest.
_CANONICAL_DIGEST = (
    "a8bcd9dfa0defdcbc20b05e528575c524f285730d66455d6c0a5863aba52641f"
)

# ── Lazy import — FileNotFoundError / ImportError become AssertionError ───────

try:
    _spec = _importlib_util.spec_from_file_location(
        "record_coverage", _RECORD_COVERAGE_PATH
    )
    if _spec is None or _spec.loader is None:
        raise ImportError("spec_from_file_location returned None")
    _rc_mod = _importlib_util.module_from_spec(_spec)
    _spec.loader.exec_module(_rc_mod)  # type: ignore[union-attr]
    _RC_AVAILABLE = True
except (FileNotFoundError, ImportError, Exception):
    _rc_mod = None  # type: ignore[assignment]
    _RC_AVAILABLE = False


def _canonical_json(value: dict) -> str:
    """Return the canonical JSON serialisation of a {str: list[str]} mapping.

    Keys are sorted; list values are sorted; no spaces.
    Matches the ADP pin in test_record_coverage.py (F1.2).
    """
    return json.dumps(
        {k: sorted(v) for k, v in value.items()},
        sort_keys=True,
        separators=(",", ":"),
    )


# ── Tests ─────────────────────────────────────────────────────────────────────


class TestCmsKindsBySourcePin:
    """Byte-pin for the CMS copy of KINDS_BY_SOURCE.

    task 3.1 creates deployment/scripts/_lib/record_coverage.py.
    Until it lands both tests fail with an AssertionError naming that task.
    Once it lands both must pass; the xfail marks are then flipped.

    The two tests are kept separate so a future reader can see:
      - that the module can be imported at all (test_cms_rc_module_available), and
      - that its KINDS_BY_SOURCE constant is byte-identical to the pinned value
        (test_cms_kinds_by_source_pin).
    """

    def test_cms_rc_module_available(self) -> None:
        """deployment/scripts/_lib/record_coverage.py must be importable.

        Fails until task 3.1 creates the file.
        """
        assert _RC_AVAILABLE, (
            f"deployment/scripts/_lib/record_coverage.py not found or not importable.\n"
            f"Expected path: {_RECORD_COVERAGE_PATH!r}\n"
            f"It is created by {_IMPLEMENTING_TASK}."
        )

    def test_cms_kinds_by_source_pin(self) -> None:
        """KINDS_BY_SOURCE canonical JSON digest must match the ADP pin (F1.2).

        Mutation caught: changing one character of the CMS constant — e.g.
        'faults' → 'fault' in the live set — changes the digest and fails here.

        Canonical form : {"agent":["faults"],"backfill":["driving"],"live":["charging","driving","faults"]}
        Pinned SHA-256 : a8bcd9dfa0defdcbc20b05e528575c524f285730d66455d6c0a5863aba52641f
        ADP counterpart: test_kinds_by_source_byte_pin (test_record_coverage.py, F1.2)
        """
        assert _RC_AVAILABLE, (
            f"deployment/scripts/_lib/record_coverage.py not found or not importable.\n"
            f"Expected path: {_RECORD_COVERAGE_PATH!r}\n"
            f"It is created by {_IMPLEMENTING_TASK}."
        )
        kinds = getattr(_rc_mod, "KINDS_BY_SOURCE", None)
        assert kinds is not None, (
            f"record_coverage.KINDS_BY_SOURCE is not defined.\n"
            f"Module: {_RECORD_COVERAGE_PATH!r}\n"
            f"Implementing task: {_IMPLEMENTING_TASK}."
        )
        canonical = _canonical_json(kinds)
        actual_digest = hashlib.sha256(canonical.encode()).hexdigest()
        assert actual_digest == _CANONICAL_DIGEST, (
            "CMS record_coverage.KINDS_BY_SOURCE has drifted from the ADP pin (F1.2).\n"
            f"  Canonical JSON    : {canonical!r}\n"
            f"  Pinned SHA-256    : {_CANONICAL_DIGEST}\n"
            f"  Actual SHA-256    : {actual_digest}\n"
            f"  Module            : {_RECORD_COVERAGE_PATH!r}\n"
            "Update both repo copies and both pin tests together.\n"
            f"ADP counterpart: test_kinds_by_source_byte_pin (test_record_coverage.py, F1.2)\n"
            f"Implementing task: {_IMPLEMENTING_TASK}."
        )
