# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for ``deployment/scripts/revin_map.py`` (convergence stage 1, decision 1)."""

import os
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import revin_map  # noqa: E402

CSP = "CS" + "PR"
DEM = "DE" + "MO"
FIVE = "5YJ" + "3E1EA1PF"


@pytest.mark.parametrize(
    "old, new",
    [
        (f"{CSP}{1:013d}", "MRDN0000001000001"),
        (f"{CSP}{79:013d}", "MRDN0000001000079"),
        (f"{DEM}{5:013d}", "MRDN0000002000005"),
        (f"{DEM}{13:013d}", "MRDN0000002000013"),
        (f"{FIVE}{1:06d}", "MRDN0000003000001"),
        (f"{FIVE}{6:06d}", "MRDN0000003000006"),
    ],
)
def test_known_pairs(old, new):
    assert revin_map.new_vin(old) == new


def test_injective_over_full_live_cohort_shape():
    olds = (
        [f"{CSP}{s:013d}" for s in range(1, 80)]
        + [f"{DEM}{s:013d}" for s in (1, 2, 3, 4, 5, 11, 12, 13)]
        + [f"{FIVE}{k:06d}" for k in range(1, 7)]
    )
    news = [revin_map.new_vin(o) for o in olds]
    assert len(set(news)) == len(olds) == 93


def test_blocks_do_not_overlap_existing_low_mrdn_sequences():
    # CMS's own MRDN VINs use sequences 1..15 (live 2026-10-02).
    existing = {f"MRDN{s:013d}" for s in range(1, 1_000)}
    olds = [f"{CSP}{s:013d}" for s in range(1, 80)]
    assert not existing & {revin_map.new_vin(o) for o in olds}


def test_every_output_is_iso_3779_shaped():
    for o in (f"{CSP}{1:013d}", f"{DEM}{13:013d}", f"{FIVE}{6:06d}"):
        assert revin_map.ISO_3779.fullmatch(revin_map.new_vin(o))


@pytest.mark.parametrize(
    "bad",
    ["MRDN0000000000005", "1FTFW1E50PFA00001", "", None, f"{CSP}{1:012d}", f"{CSP}ABCDEFGHIJKLM",
     f"{DEM}{0:013d}", f"{FIVE}{1:07d}"],
)
def test_refuses_anything_else(bad):
    with pytest.raises(ValueError):
        revin_map.new_vin(bad)


def test_seed_helper_matches_migration():
    assert revin_map.new_vin_for_seed("csp", 31) == revin_map.new_vin(f"{CSP}{31:013d}")
    assert revin_map.new_vin_for_seed("dem", 5) == revin_map.new_vin(f"{DEM}{5:013d}")
    assert revin_map.new_vin_for_seed("5yj", 3) == revin_map.new_vin(f"{FIVE}{3:06d}")
    # gen block: not a migration output; direct offset check.
    assert revin_map.new_vin_for_seed("gen", 1) == "MRDN0000004000001"
    assert revin_map.new_vin_for_seed("gen", 18) == "MRDN0000004000018"
    with pytest.raises(ValueError):
        revin_map.new_vin_for_seed("ford", 1)


def test_file_contains_no_legacy_vin_literal():
    import re
    src = open(revin_map.__file__).read()
    assert not re.search(r"(CS" r"PR|DE" r"MO)[0-9]{13}|5YJ3E1EA1PF[0-9]{6}", src)
