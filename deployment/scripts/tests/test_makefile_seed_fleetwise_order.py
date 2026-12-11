# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""
S1 (issue 2026-12-05-seed-fleetwise-order-mret): For seed-fleetwise, phase-seeds,
seed-all-demo-data, bootstrap-demo and inject-everything the printed commands appear in
the order:
  1. seed_decoder_and_campaign.py
  2. seed_diag_fault_signals.py … --apply
  3. generate_decoder_manifest.py

generate_decoder_manifest.py appears exactly once per invocation.
Exit code 0 (no "No rule to make target").
"""
from __future__ import annotations

import os
import subprocess

_HERE = os.path.dirname(os.path.abspath(__file__))
_DEPLOYMENT_DIR = os.path.abspath(os.path.join(_HERE, "../.."))

_MAKE_FLAGS = [
    "DEPLOYMENT_STAGE=staging",
    "AWS_REGION=us-west-2",
    "AWS_PROFILE=x",
]

_TARGETS = [
    "seed-fleetwise",
    "phase-seeds",
    "seed-all-demo-data",
    "bootstrap-demo",
    "inject-everything",
]


def _dry_run(target: str) -> str:
    env = dict(os.environ)
    # Unset real credentials so make -n can't accidentally call AWS.
    for k in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN",
              "AWS_PROFILE", "AWS_DEFAULT_PROFILE"):
        env.pop(k, None)
    result = subprocess.run(
        ["make", "-n", "-C", _DEPLOYMENT_DIR, target] + _MAKE_FLAGS,
        capture_output=True, text=True, env=env,
    )
    assert result.returncode == 0, (
        f"make -n {target} exited {result.returncode}:\n"
        f"stdout: {result.stdout[-1500:]}\nstderr: {result.stderr[-500:]}"
    )
    return result.stdout


def _order_ok(output: str) -> tuple[bool, str]:
    """Return (True, '') if the three scripts appear in the required order, else (False, reason)."""
    lines = output.splitlines()

    def _find(pattern: str) -> int:
        for i, ln in enumerate(lines):
            if pattern in ln:
                return i
        return -1

    idx_seed = _find("seed_decoder_and_campaign.py")
    idx_diag = _find("seed_diag_fault_signals.py")
    idx_gen  = _find("generate_decoder_manifest.py")

    if idx_seed == -1:
        return False, "seed_decoder_and_campaign.py not found in output"
    if idx_diag == -1:
        return False, "seed_diag_fault_signals.py not found in output"
    if idx_gen == -1:
        return False, "generate_decoder_manifest.py not found in output"

    # Verify --apply flag on the diag line.
    diag_line = lines[idx_diag]
    if "--apply" not in diag_line:
        return False, f"seed_diag_fault_signals.py line missing --apply: {diag_line!r}"

    if not (idx_seed < idx_diag < idx_gen):
        return False, (
            f"wrong order: seed_decoder={idx_seed}, "
            f"seed_diag={idx_diag}, generate={idx_gen}"
        )
    return True, ""


def _gen_count(output: str) -> int:
    return sum(1 for ln in output.splitlines() if "generate_decoder_manifest.py" in ln)


def test_seed_fleetwise_order():
    out = _dry_run("seed-fleetwise")
    ok, reason = _order_ok(out)
    assert ok, f"seed-fleetwise order wrong: {reason}\n---\n{out}"
    assert _gen_count(out) == 1, (
        f"generate_decoder_manifest.py appears {_gen_count(out)} times in seed-fleetwise output"
    )


def test_phase_seeds_order():
    out = _dry_run("phase-seeds")
    ok, reason = _order_ok(out)
    assert ok, f"phase-seeds order wrong: {reason}\n---\n{out}"
    assert _gen_count(out) == 1, (
        f"generate_decoder_manifest.py appears {_gen_count(out)} times in phase-seeds output"
    )


def test_seed_all_demo_data_order():
    out = _dry_run("seed-all-demo-data")
    ok, reason = _order_ok(out)
    assert ok, f"seed-all-demo-data order wrong: {reason}\n---\n{out}"
    assert _gen_count(out) == 1, (
        f"generate_decoder_manifest.py appears {_gen_count(out)} times in seed-all-demo-data output"
    )


def test_bootstrap_demo_order():
    out = _dry_run("bootstrap-demo")
    ok, reason = _order_ok(out)
    assert ok, f"bootstrap-demo order wrong: {reason}\n---\n{out}"
    assert _gen_count(out) == 1, (
        f"generate_decoder_manifest.py appears {_gen_count(out)} times in bootstrap-demo output"
    )


def test_inject_everything_order():
    out = _dry_run("inject-everything")
    ok, reason = _order_ok(out)
    assert ok, f"inject-everything order wrong: {reason}\n---\n{out}"
    assert _gen_count(out) == 1, (
        f"generate_decorator_manifest.py appears {_gen_count(out)} times in inject-everything output"
    )


def test_bootstrap_demo_no_upload_decoder_manifest():
    """bootstrap-demo step 4 must not call the now-nonexistent upload-decoder-manifest target."""
    out = _dry_run("bootstrap-demo")
    for ln in out.splitlines():
        assert "upload-decoder-manifest" not in ln or "generate-and-upload-decoder-manifest" in ln, (
            f"bootstrap-demo still calls upload-decoder-manifest: {ln!r}"
        )
