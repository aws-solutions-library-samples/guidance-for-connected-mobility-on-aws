#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Download COVESA VSS 6.1 to the build cache and check it against the recorded SHA-256 (prompt 415).

COVESA VSS is not shipped in this repo (user 2026-12-17). This fetches each file listed in
``deployment/config/vss/vss-6.1.source.json`` to ``deployment/.cache/vss/`` (or ``$CMS_VSS_CACHE_DIR``) and refuses a
file whose SHA-256 differs. Exit 0 with the cached paths printed; exit 1 with the reason otherwise.

Usage: python3 deployment/scripts/fetch_vss.py [--refresh]
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _lib import vss_fetch  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--refresh", action="store_true", help="download again even if a verified copy is cached")
    args = ap.parse_args(argv)
    try:
        paths = vss_fetch.ensure_all(refresh=args.refresh)
    except vss_fetch.VssFetchError as exc:
        print(f"fetch_vss: {exc}", file=sys.stderr)
        return 1
    for p in paths:
        print(f"fetch_vss: verified {p}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
