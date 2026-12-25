# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The published sim-service context holds the same files as an asset-mode build.

issues/2026-12-18-published-sim-image-drops-nested-json/: stage_ecr_resources.sh (the context of
``make publish-public-ecr``) applied ``.dockerignore``'s ``*.json`` at every depth, so the published image lost
``scenarios/conversions-6.1.json`` (simulation_api fails at import) and ``can/signal_fqn.json`` (CanBinding), which
an asset-mode build keeps. Docker matches a slash-free ``.dockerignore`` pattern at the context root only.

These tests run the real script on a copy of this repo's simulation sources (no Docker, no AWS) and compare its
output with ``simulation_stack._stage_sim_service_context()`` followed by Docker's root-level ``.dockerignore``.
"""
from __future__ import annotations

import fnmatch
import os
import pathlib
import shutil
import subprocess
import sys

import pytest

_REPO = pathlib.Path(__file__).resolve().parents[3]
_SCRIPT = _REPO / "deployment" / "scripts" / "stage_ecr_resources.sh"
_SIM = _REPO / "services" / "simulation"
_SHARED = _REPO / "services" / "_shared"
_RENAMES = _REPO / "deployment" / "config" / "vss" / "renames-6.1.json"

# Files the simulator opens at run time from a nested directory (the two the old prune dropped).
_RUNTIME_NESTED = ("scenarios/conversions-6.1.json", "can/signal_fqn.json")
_KEY_SUFFIXES = (".pem", ".key", ".crt", ".p12", ".pfx")
_KEY_PREFIXES = ("id_rsa", "id_ecdsa", "id_ed25519")


def _skeleton(root: pathlib.Path, sim_src: pathlib.Path = _SIM, shared_src: pathlib.Path = _SHARED) -> pathlib.Path:
    scripts = root / "deployment" / "scripts"
    scripts.mkdir(parents=True)
    shutil.copy2(_SCRIPT, scripts / _SCRIPT.name)
    shutil.copytree(sim_src, root / "services" / "simulation", ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copytree(shared_src, root / "services" / "_shared", ignore=shutil.ignore_patterns("__pycache__"))
    (root / "deployment" / "config" / "vss").mkdir(parents=True)
    shutil.copy2(_RENAMES, root / "deployment" / "config" / "vss" / _RENAMES.name)
    return scripts / _SCRIPT.name


def _run(script: pathlib.Path) -> subprocess.CompletedProcess:
    return subprocess.run(["bash", str(script)], capture_output=True, text=True)


def _files(root: pathlib.Path) -> set[str]:
    return {
        str(p.relative_to(root))
        for p in root.rglob("*")
        if p.is_file() and "__pycache__" not in p.parts
    }


def _asset_context(root: pathlib.Path, out: pathlib.Path) -> pathlib.Path:
    """What an asset-mode build hands Docker, after Docker applies .dockerignore."""
    # stacks.simulation_stack imports aws_cdk, and jsii starts `node` at import. CI's deployment-scripts-tests image
    # has no node (v0.6.1 S11); skip there, run wherever node is installed.
    if shutil.which("node") is None:
        pytest.skip("needs node (stacks.simulation_stack imports aws_cdk)")
    sys.path.insert(0, str(_REPO / "deployment"))
    try:
        from stacks import simulation_stack as ss
    finally:
        sys.path.pop(0)
    sim = root / "services" / "simulation"
    saved = (ss._SIM_SERVICE_SRC_DIR, ss._SHARED_SRC_DIR, ss._VSS_RENAMES_SRC, ss._SIM_SERVICE_BUILD_DIR)
    try:
        ss._SIM_SERVICE_SRC_DIR = str(sim)
        ss._SHARED_SRC_DIR = str(root / "services" / "_shared")
        ss._VSS_RENAMES_SRC = str(root / "deployment" / "config" / "vss" / _RENAMES.name)
        ss._SIM_SERVICE_BUILD_DIR = str(out)
        ctx = pathlib.Path(ss._stage_sim_service_context())
    finally:
        (ss._SIM_SERVICE_SRC_DIR, ss._SHARED_SRC_DIR, ss._VSS_RENAMES_SRC, ss._SIM_SERVICE_BUILD_DIR) = saved
    # Docker: a slash-free pattern matches entries at the context root only.
    for line in (sim / ".dockerignore").read_text().splitlines():
        pat = line.strip().rstrip("/")
        if not pat or pat.startswith(("#", "!")):
            continue
        assert "/" not in pat, f"reference model handles root-level patterns only: {pat}"
        for entry in list(ctx.iterdir()):
            if fnmatch.fnmatchcase(entry.name, pat):
                shutil.rmtree(entry) if entry.is_dir() else entry.unlink()
    # The one deliberate difference: the published context drops key material and fwe_config/ at any depth
    # (security review c1 W1), since it becomes a public image.
    for p in sorted(ctx.rglob("*"), key=lambda q: len(q.parts), reverse=True):
        n = p.name.lower()
        if p.exists() and (p.name == "fwe_config" or n.endswith(_KEY_SUFFIXES) or n.startswith(_KEY_PREFIXES)):
            shutil.rmtree(p) if p.is_dir() else p.unlink()
    return ctx


def test_published_context_equals_the_asset_context(tmp_path):
    script = _skeleton(tmp_path / "repo")
    proc = _run(script)
    assert proc.returncode == 0, proc.stderr
    staged = tmp_path / "repo" / "deployment" / "ecr" / "cms-sim-service"
    asset = _asset_context(tmp_path / "repo", tmp_path / "asset")
    missing = sorted(_files(asset) - _files(staged))
    extra = sorted(_files(staged) - _files(asset))
    assert missing == [] and extra == [], f"published lacks {missing}; published adds {extra}"


def test_runtime_nested_files_are_in_the_published_context(tmp_path):
    script = _skeleton(tmp_path / "repo")
    assert _run(script).returncode == 0
    staged = tmp_path / "repo" / "deployment" / "ecr" / "cms-sim-service"
    for rel in _RUNTIME_NESTED:
        assert (staged / rel).read_bytes() == (_SIM / rel).read_bytes(), rel


def test_root_level_dockerignore_entries_are_still_pruned(tmp_path):
    sim = tmp_path / "sim"
    shutil.copytree(_SIM, sim, ignore=shutil.ignore_patterns("__pycache__"))
    (sim / "route_cache.json").write_text("{}")
    (sim / "planted.pem").write_text("x")
    (sim / "fwe_config").mkdir(exist_ok=True)
    (sim / "fwe_config" / "certificate.pem").write_text("x")
    (sim / "can" / "nested-kept.json").write_text("{}")
    script = _skeleton(tmp_path / "repo", sim_src=sim)
    assert _run(script).returncode == 0
    for name in ("cms-sim-service", "cms-fwe-agent"):
        staged = tmp_path / "repo" / "deployment" / "ecr" / name
        assert not (staged / "route_cache.json").exists(), name
        assert not (staged / "planted.pem").exists(), name
        assert not (staged / "fwe_config").exists(), name
        assert not (staged / "tests").exists(), name
        assert not (staged / "enhanced_historical_data_injector.py").exists(), name
        assert (staged / "can" / "nested-kept.json").is_file(), name


def test_nested_key_material_is_pruned_from_both_contexts(tmp_path):
    """A key or cert inside a COPYed folder must not reach the public image (security review c1 W1)."""
    sim = tmp_path / "sim"
    shutil.copytree(_SIM, sim, ignore=shutil.ignore_patterns("__pycache__"))
    planted = ["live_tier/x.pem.key", "scenarios/sub/y.crt", "can/z.pem", "live_tier/fwe_config/private.key",
               "live_tier/DEV.KEY", "scenarios/id_rsa", "can/device.p12"]
    for rel in planted:
        (sim / rel).parent.mkdir(parents=True, exist_ok=True)
        (sim / rel).write_text("-----BEGIN PRIVATE KEY-----\n")
    (sim / "live_tier" / "fwe_config" / "settings.txt").write_text("x")
    shared = tmp_path / "shared"
    shutil.copytree(_SHARED, shared, ignore=shutil.ignore_patterns("__pycache__"))
    (shared / "sub").mkdir(exist_ok=True)
    (shared / "sub" / "k.pem").write_text("-----BEGIN PRIVATE KEY-----\n")
    script = _skeleton(tmp_path / "repo", sim_src=sim, shared_src=shared)
    proc = _run(script)
    assert proc.returncode == 0, proc.stderr
    for name in ("cms-sim-service", "cms-fwe-agent"):
        staged = tmp_path / "repo" / "deployment" / "ecr" / name
        for rel in planted:
            assert not (staged / rel).exists(), f"{name}: {rel}"
        assert not (staged / "live_tier" / "fwe_config").exists(), name
        assert (staged / "scenarios" / "sub").is_dir(), name
    staged_shared = tmp_path / "repo" / "deployment" / "ecr" / "cms-sim-service" / "_shared"
    assert staged_shared.is_dir() and not (staged_shared / "sub" / "k.pem").exists()


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_key_left_after_a_failed_delete_stops_staging(tmp_path):
    """The leftover check fails closed when the prune can't delete a key (security review c3 S1; mutant M14)."""
    sim = tmp_path / "sim"
    shutil.copytree(_SIM, sim, ignore=shutil.ignore_patterns("__pycache__"))
    script = _skeleton(tmp_path / "repo", sim_src=sim)
    # Plant the key in the copy the script makes: a read-only folder in the source would stop `cp -R` instead.
    staged_ro = "live_tier/ro"
    src_ro = tmp_path / "repo" / "services" / "simulation" / staged_ro
    src_ro.mkdir(parents=True)
    (src_ro / "a.key").write_text("-----BEGIN PRIVATE KEY-----\n")
    src_ro.chmod(0o555)
    try:
        proc = _run(script)
    finally:
        src_ro.chmod(0o755)
        for name in ("cms-sim-service", "cms-fwe-agent"):
            ro = tmp_path / "repo" / "deployment" / "ecr" / name / staged_ro
            if ro.exists():
                ro.chmod(0o755)
    assert proc.returncode != 0
    assert "key material still in" in proc.stderr


@pytest.mark.parametrize("pattern", ["can/*.json", "**/*.pem"])
def test_pattern_with_a_slash_is_refused(tmp_path, pattern):
    sim = tmp_path / "sim"
    shutil.copytree(_SIM, sim, ignore=shutil.ignore_patterns("__pycache__"))
    with open(sim / ".dockerignore", "a", encoding="utf-8") as fh:
        fh.write(f"\n{pattern}\n")
    script = _skeleton(tmp_path / "repo", sim_src=sim)
    proc = _run(script)
    assert proc.returncode != 0
    assert "slash" in proc.stderr


def test_negation_that_reincludes_an_excluded_entry_is_refused(tmp_path):
    """Docker would keep keep.json; this script can't model that, so it must stop (review c1 S1)."""
    sim = tmp_path / "sim"
    shutil.copytree(_SIM, sim, ignore=shutil.ignore_patterns("__pycache__"))
    (sim / "keep.json").write_text("{}")
    with open(sim / ".dockerignore", "a", encoding="utf-8") as fh:
        fh.write("\n!keep.json\n")
    proc = _run(_skeleton(tmp_path / "repo", sim_src=sim))
    assert proc.returncode != 0
    assert "re-includes 'keep.json'" in proc.stderr


def test_negation_of_an_entry_nothing_excludes_is_accepted(tmp_path):
    """`!requirements.txt` (today's only negation) re-includes nothing, so staging proceeds."""
    sim = tmp_path / "sim"
    shutil.copytree(_SIM, sim, ignore=shutil.ignore_patterns("__pycache__"))
    assert "!requirements.txt" in (sim / ".dockerignore").read_text().splitlines()
    proc = _run(_skeleton(tmp_path / "repo", sim_src=sim))
    assert proc.returncode == 0, proc.stderr
    assert (tmp_path / "repo" / "deployment" / "ecr" / "cms-sim-service" / "requirements.txt").is_file()
