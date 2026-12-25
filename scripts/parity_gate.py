#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Parity gate for the platform-core split (spec 2026-12-17-platform-core-modules).

Usage: ``parity_gate.py <cdk-diff-output-file>``

Reads the text ``cdk diff`` printed and exits 1 when it shows a resource removal (a ``[-]`` line at column 0 in a
``Resources`` section, any type) or a replacement (``(requires replacement)`` or ``(may cause replacement)``),
printing each offending line. A removed output (``[-] Output`` in an ``Outputs`` section) is printed as
``notice: <line>`` and does not fail the gate. Any section header ends ``Resources``. Summary text goes to stderr.
ANSI colour escapes are stripped before matching and printing. A missing, empty or blank file exits 2. The caller
checks cdk's own exit status: a diff cdk cut short with an error is not this gate's to detect.
Exits 0 otherwise.

Stub: Group 6 builds it.
"""
import sys


def offending_lines(diff_text: str) -> list:
    """Lines of ``diff_text`` that show a removal or a replacement."""
    raise NotImplementedError("parity gate: built in Group 6")


def main(argv=None) -> int:
    raise NotImplementedError("parity gate: built in Group 6")


if __name__ == "__main__":
    sys.exit(main())
