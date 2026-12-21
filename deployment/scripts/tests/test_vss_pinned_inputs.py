# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""COVESA VSS 6.1 is downloaded at build time, not shipped (user 2026-12-17, prompt 415; VSS spec T3.1b).

- The recorded SHA-256 is the v6.1 release asset's (release-listed digest sha256:5dc88338...5a52).
- No COVESA file is tracked anywhere in the repo again: not the four files vendored until prompt 415 (git blob IDs of
  the v6.1 CSV, OBD overlay and LICENSE), not any file carrying COVESA's header lines or a VSS description sentence
  found in every release format, and ``deployment/config/vss/`` holds only CMS files.
- NOTICE says the build downloads VSS 6.1 (source URL, MPL-2.0) and names no vendored copy.
"""
import json
import os
import subprocess

import pytest

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
_VSS_DIR = os.path.join(_REPO_ROOT, "deployment", "config", "vss")
_SOURCE = os.path.join(_VSS_DIR, "vss-6.1.source.json")

RELEASE_CSV_SHA256 = "5dc8833828822db936d0b2884177b8ab9700bd582b2beaeab7e75c82b79c5a52"
RELEASE_CSV_URL = "https://github.com/COVESA/vehicle_signal_specification/releases/download/v6.1/vss.csv"
OBD_URL = "https://raw.githubusercontent.com/COVESA/vehicle_signal_specification/v6.1/overlays/extensions/OBD/OBD.vspec"
OBD_SHA256 = "d130378fceeece3846ea42191c0cfa68a53573ab8b1e8b4610c5925b5350ad2d"

# Git blob IDs (`git hash-object`) of the COVESA v6.1 files this repo vendored until prompt 415.
COVESA_BLOBS = {
    "4281cb5bc14c8d858b888588f6999f3930b8de80": "VSS 6.1 vss.csv",
    "61512bddd5664ab970134c806ff84f89ac741f36": "VSS 6.1 overlays/extensions/OBD.vspec",
    "d59083669c649bb05c10855a8d431f9970c37667": "VSS 6.1 overlays/extensions/OBD/OBD.vspec",
    "a612ad9813b006ce81d1ee438dd784da99a54007": "VSS 6.1 LICENSE (MPL-2.0)",
}

# Lines only COVESA's own files carry (split so this file doesn't match itself).
# The description sentence is in the VSS release's CSV, JSON, YAML, FIDL and vspec formats and nowhere in CMS text
# (not in vss.idl, which carries no branch descriptions). Records quoting these markers trip the guard: paraphrase.
COVESA_MARKERS = (
    "Contributors to " + "COVESA",
    "Signal,Type,DataType," + "Deprecated,Unit,Min,Max,Desc",
    "Engine-specific data, stopping at the bell " + "housing.",
)

# Everything in deployment/config/vss/ is CMS data (rename maps, conversions, value maps, retired IDs, the fetch
# source record). Adding a file here is a classification decision: COVESA content goes in vss-6.1.source.json.
CMS_VSS_FILES = frozenset({
    "cleanup-6.1.json",
    "conversions-6.1.json",
    "renames-6.1.json",
    "renames-by-id-6.1.json",
    "retired-ids-6.1.json",
    "value-maps-6.1.json",
    "vss-6.1.source.json",
})


def _git(*args):
    try:
        return subprocess.run(["git", "-C", _REPO_ROOT, *args], check=True, capture_output=True, text=True).stdout
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("not a git checkout")


def test_recorded_sha256_is_the_release_assets():
    src = json.load(open(_SOURCE, encoding="utf-8"))
    entry = src["files"]["vss-6.1.csv"]
    assert entry == {"url": RELEASE_CSV_URL, "sha256": RELEASE_CSV_SHA256}
    # The OBD overlay include file classify.py reads (security review p415 c1 S1): the digest of the copy vendored
    # until prompt 415.
    assert src["files"]["obd-overlay/OBD/OBD.vspec"] == {"url": OBD_URL, "sha256": OBD_SHA256}
    assert set(src["files"]) == {"vss-6.1.csv", "obd-overlay/OBD/OBD.vspec"}
    assert src["license"] == "MPL-2.0"


def test_no_covesa_file_is_tracked_by_content():
    hits = []
    for line in _git("ls-files", "-s", "-z").split("\0"):
        if not line:
            continue
        meta, path = line.split("\t", 1)
        blob = meta.split()[1]
        if blob in COVESA_BLOBS:
            hits.append((path, COVESA_BLOBS[blob]))
    assert not hits, f"COVESA files are committed again (the build downloads VSS; prompt 415): {hits}"


@pytest.mark.parametrize("marker", COVESA_MARKERS)
def test_no_tracked_file_carries_covesa_text(marker):
    try:
        out = subprocess.run(["git", "-C", _REPO_ROOT, "grep", "-l", "-I", "-F", marker],
                             capture_output=True, text=True)
    except OSError:
        pytest.skip("git not available")
    if out.returncode not in (0, 1):
        pytest.skip("not a git checkout")
    assert out.stdout.strip() == "", f"COVESA text committed again (prompt 415): {out.stdout.split()}"


def test_config_vss_holds_only_cms_files():
    tracked = {p[len("deployment/config/vss/"):] for p in _git("ls-files", "deployment/config/vss/").split()}
    assert tracked == CMS_VSS_FILES


def test_vss_cache_is_gitignored():
    _git("rev-parse", "--git-dir")  # skips outside a git checkout
    # A .vspec path: the older `*.csv` rule would hide a missing .cache/ rule for the CSV (review p415 c1 W2).
    out = subprocess.run(["git", "-C", _REPO_ROOT, "check-ignore", "-q", "--no-index",
                          "deployment/.cache/vss/obd-overlay/OBD/OBD.vspec"], capture_output=True, text=True)
    assert out.returncode == 0, "deployment/.cache/vss/ must be gitignored"


def test_notice_says_the_build_downloads_vss():
    with open(os.path.join(_REPO_ROOT, "NOTICE"), encoding="utf-8") as f:
        notice = f.read()
    assert "COVESA Vehicle Signal Specification (VSS) 6.1" in notice
    assert "Mozilla Public License, Version 2.0 (MPL-2.0)" in notice
    assert RELEASE_CSV_URL in notice
    assert "not included in this repository" in notice
    for gone in ("deployment/config/vss/LICENSE", "deployment/config/vss/vss-6.1.csv", "obd-overlay"):
        assert gone not in notice, f"NOTICE still names the vendored {gone}"
