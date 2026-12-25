# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Every unit that maps retired signal IDs at ingest bundles a byte-equal copy of
``deployment/config/vss/retired-ids-6.1.json`` (spec 2026-12-07-vss-6-1-signal-alignment D10); LKS ingest also
bundles ``cleanup-6.1.json`` for its ``decoder_from`` (review g3d2 W1). The Java readers convert old-snapshot samples
with ``conversions-6.1.json`` (D11, T3.10 U2a), bundled once in fwe-decode (``VssUnitConversions``), which both the
processor's and the lake writer's jars shade in. ``value-maps-6.1.json`` (D2/D11 ``VALUE_MAP``, T3.10 U3) is bundled
the same way (fwe-decode ``VssValueMaps``, LKS ``vss_values.py``); the commands Lambda carries its own copy as a
Python literal, checked against the file by ``services/commands/tests/test_command_value_maps.py``.

Mutation guard: a bundled copy that differs by one entry → test_retired_ids_copies_are_byte_equal (or
test_cleanup_copies_are_byte_equal, test_conversions_copies_are_byte_equal,
test_value_maps_copies_are_byte_equal) FAILs.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

_REPO = Path(__file__).resolve().parents[3]
CANON = "deployment/config/vss/retired-ids-6.1.json"
CLEANUP_CANON = "deployment/config/vss/cleanup-6.1.json"

BUNDLED_RETIRED_IDS = (
    "modules/flink/src/main/resources/vss/retired-ids-6.1.json",        # FWTelemetryProcessor
    "modules/fwe-lake-writer/src/main/resources/vss/retired-ids-6.1.json",  # lake writer (RetiredIds)
    "services/lks_ingest/vss/retired-ids-6.1.json",                     # LKS ingest (retired_ids.py)
)


CONVERSIONS_CANON = "deployment/config/vss/conversions-6.1.json"
BUNDLED_CONVERSIONS = (
    "modules/fwe-decode/src/main/resources/vss/conversions-6.1.json",   # FWTelemetryProcessor + lake writer
    "services/lks_ingest/vss/conversions-6.1.json",                     # LKS ingest (U2b)
    "services/simulation/scenarios/conversions-6.1.json",               # simulator image (U5a, U5b)
)

VALUE_MAPS_CANON = "deployment/config/vss/value-maps-6.1.json"
BUNDLED_VALUE_MAPS = (
    "modules/fwe-decode/src/main/resources/vss/value-maps-6.1.json",   # FWTelemetryProcessor + lake writer (U3)
    "services/lks_ingest/vss/value-maps-6.1.json",                     # LKS ingest (vss_values.py, U3)
)

BUNDLED_CLEANUP = (
    "services/lks_ingest/vss/cleanup-6.1.json",                         # LKS ingest (retired_ids.DECODER_FROM)
)


def test_cleanup_copies_are_byte_equal():
    canon = (_REPO / CLEANUP_CANON).read_bytes()
    got = {p: (_REPO / p).is_file() and (_REPO / p).read_bytes() == canon for p in BUNDLED_CLEANUP}
    assert got == {p: True for p in BUNDLED_CLEANUP}


def test_no_unlisted_cleanup_copy():
    out = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "--", "*cleanup-6.1.json"],
        cwd=_REPO, capture_output=True, text=True, check=True,
    ).stdout.split()
    found = {p for p in out if not p.startswith((".kiro/", "issues/"))}
    assert found == {CLEANUP_CANON, *BUNDLED_CLEANUP}


def test_retired_ids_copies_are_byte_equal():
    canon = (_REPO / CANON).read_bytes()
    got = {p: (_REPO / p).is_file() and (_REPO / p).read_bytes() == canon for p in BUNDLED_RETIRED_IDS}
    assert got == {p: True for p in BUNDLED_RETIRED_IDS}


def test_no_unlisted_copy():
    """A new bundled copy must be added to the list above so it is checked (tracked or untracked, not ignored)."""
    out = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "--", "*retired-ids-6.1.json"],
        cwd=_REPO, capture_output=True, text=True, check=True,
    ).stdout.split()
    found = {p for p in out if not p.startswith((".kiro/", "issues/"))}
    assert found == {CANON, *BUNDLED_RETIRED_IDS}


def test_conversions_copies_are_byte_equal():
    canon = (_REPO / CONVERSIONS_CANON).read_bytes()
    got = {p: (_REPO / p).is_file() and (_REPO / p).read_bytes() == canon for p in BUNDLED_CONVERSIONS}
    assert got == {p: True for p in BUNDLED_CONVERSIONS}


def test_no_unlisted_conversions_copy():
    """A new bundled copy must be added to the list above so it is checked (tracked or untracked, not ignored)."""
    out = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "--", "*conversions-6.1.json"],
        cwd=_REPO, capture_output=True, text=True, check=True,
    ).stdout.split()
    found = {p for p in out if not p.startswith((".kiro/", "issues/"))}
    assert found == {CONVERSIONS_CANON, *BUNDLED_CONVERSIONS}


def test_value_maps_copies_are_byte_equal():
    canon = (_REPO / VALUE_MAPS_CANON).read_bytes()
    got = {p: (_REPO / p).is_file() and (_REPO / p).read_bytes() == canon for p in BUNDLED_VALUE_MAPS}
    assert got == {p: True for p in BUNDLED_VALUE_MAPS}


def test_no_unlisted_value_maps_copy():
    """A new bundled copy must be added to the list above so it is checked (tracked or untracked, not ignored)."""
    out = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "--", "*value-maps-6.1.json"],
        cwd=_REPO, capture_output=True, text=True, check=True,
    ).stdout.split()
    found = {p for p in out if not p.startswith((".kiro/", "issues/"))}
    assert found == {VALUE_MAPS_CANON, *BUNDLED_VALUE_MAPS}
