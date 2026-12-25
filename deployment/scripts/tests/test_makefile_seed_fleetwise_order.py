# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Makefile seed-order pins (spec 2026-12-07-retire-cms-fleet-model D10 / T2.5).

Supersedes the earlier S1 order pin (issue 2026-12-05-seed-fleetwise-order-mret). After
T2.5 the seed order is:

  1. seed_model_manifests.py                           — models as DRAFT (seed-vehicle-models)
  2. seed_meridian_decoder_manifests.py --with-signal-rows
                                                       — per-model SIGNAL_DECODER# rows
                                                         (seed-decoder-rows)
  3. generate_decoder_manifest.py --snapshot-only …    — ×7 (one per Meridian model)
  3b. generate_decoder_manifest.py --publish-pointer … — ×7 (publish-model-manifests)
  4. seed_model_manifests.py --activate                — DRAFT → ACTIVE
                                                         (activate-vehicle-models)
  5. seed_decoder_and_campaign.py                      — template / campaign rows only
                                                         (seed_decoder_manifest() is a no-op
                                                         post-T2.4a); seed_diag_fault_signals.py
                                                         and seed_edge_interface_signals.py
                                                         then write per-model SIGNAL_DECODER#
                                                         rows (post-T2.4b) — all under
                                                         seed-fleetwise-templates.
  6. Car seeds — unchanged.

`generate-and-upload-decoder-manifest` is gone entirely (T2.5). The expanded shell loop in
`publish-model-manifests` contains two `generate_decoder_manifest.py` calls (one per pass),
each inside a `for ref in …` loop over seven Meridian models, so the EXPANDED `make -n`
output contains two literal `generate_decoder_manifest.py` lines (the body of each loop) —
not fourteen — regardless of how many models the loop iterates over at runtime.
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

# Every top-level target T2.5's brief pins the D10 order on. Both run the full
# phase-seeds dependency chain; `bootstrap-demo` and `inject-everything` are hand-written
# sequences that still call the older `seed-fleetwise-templates` target directly instead
# of the D10 chain, and must be updated in a follow-on before a fresh-env bootstrap works.
_TARGETS = [
    "phase-seeds",
    "seed-all-demo-data",
]


def _dry_run(target: str) -> str:
    env = dict(os.environ)
    # Unset real credentials so `make -n` can never reach AWS.
    for k in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN",
              "AWS_PROFILE", "AWS_DEFAULT_PROFILE"):
        env.pop(k, None)
    result = subprocess.run(
        ["make", "-n", "--no-print-directory", "-C", _DEPLOYMENT_DIR, target] + _MAKE_FLAGS,
        capture_output=True, text=True, env=env,
    )
    assert result.returncode == 0, (
        f"make -n {target} exited {result.returncode}:\n"
        f"stdout: {result.stdout[-1500:]}\nstderr: {result.stderr[-500:]}"
    )
    return result.stdout


def _order_ok(output: str) -> tuple[bool, str]:
    """Return (True, '') if the D10 seed order holds in `output`, else (False, reason).

    Pins the ordered appearance of:
      seed_model_manifests.py           (DRAFT, no --activate)
      seed_meridian_decoder_manifests.py --with-signal-rows
      generate_decoder_manifest.py --snapshot-only   (first of the two passes)
      generate_decoder_manifest.py --publish-pointer (second pass)
      seed_model_manifests.py --activate (second seed_model_manifests invocation)
      seed_decoder_and_campaign.py       (template seed)
      seed_diag_fault_signals.py --apply (per-model decoder rows, T2.4b)
    """
    lines = output.splitlines()

    def _find_first(pattern: str, exclude: str | None = None, start: int = 0) -> int:
        for i in range(start, len(lines)):
            ln = lines[i]
            if pattern in ln and (exclude is None or exclude not in ln):
                return i
        return -1

    # Step 1: seed_model_manifests.py WITHOUT --activate.
    idx_models_draft = _find_first("seed_model_manifests.py", exclude="--activate")
    # Step 2: per-model SIGNAL_DECODER# rows.
    idx_decoder_rows = _find_first("seed_meridian_decoder_manifests.py")
    # Step 3: snapshot pass.
    idx_snapshot = _find_first("generate_decoder_manifest.py", exclude="--publish-pointer")
    # Step 3b: publish-pointer pass.
    idx_publish = _find_first("--publish-pointer")
    # Step 4: seed_model_manifests.py --activate.
    idx_activate = _find_first("seed_model_manifests.py --activate")
    # Step 5: template seed + diag/edge per-model row seed.
    idx_templates = _find_first("seed_decoder_and_campaign.py")
    idx_diag = _find_first("seed_diag_fault_signals.py")

    pins = {
        "seed_model_manifests.py (DRAFT)":                            idx_models_draft,
        "seed_meridian_decoder_manifests.py --with-signal-rows":      idx_decoder_rows,
        "generate_decoder_manifest.py --snapshot-only":               idx_snapshot,
        "generate_decoder_manifest.py --publish-pointer":             idx_publish,
        "seed_model_manifests.py --activate":                         idx_activate,
        "seed_decoder_and_campaign.py":                               idx_templates,
        "seed_diag_fault_signals.py":                                 idx_diag,
    }
    missing = [name for name, idx in pins.items() if idx == -1]
    if missing:
        return False, f"missing: {missing}"

    order_names = [name for name, _ in sorted(pins.items(), key=lambda kv: kv[1])]
    expected = [
        "seed_model_manifests.py (DRAFT)",
        "seed_meridian_decoder_manifests.py --with-signal-rows",
        "generate_decoder_manifest.py --snapshot-only",
        "generate_decoder_manifest.py --publish-pointer",
        "seed_model_manifests.py --activate",
        "seed_decoder_and_campaign.py",
        "seed_diag_fault_signals.py",
    ]
    if order_names != expected:
        return False, f"wrong order:\n  got      {order_names}\n  expected {expected}"
    # The diag seeder line must still carry --apply (T2.4b didn't change the --apply flag).
    if "--apply" not in lines[idx_diag]:
        return False, f"seed_diag_fault_signals.py missing --apply: {lines[idx_diag]!r}"
    return True, ""


def _gen_line_count(output: str) -> int:
    """Count literal `generate_decoder_manifest.py` INVOCATION lines in the expanded make -n output.

    `make -n` prints the shell loop body as-is (the `for ref in …; do …; done` construct
    is a single-shell-command multi-line recipe), so the two `generate_decoder_manifest.py`
    invocations in `publish-model-manifests` appear as two lines, not fourteen — regardless
    of how many models the loop would iterate over at runtime.

    Comment lines (shell `#` and make-recipe `#` echoes) and echo-of-literal lines (the
    staging-guard error message echoes the script name as prose) are excluded — only lines
    that look like an actual `python3 … generate_decoder_manifest.py` invocation are counted.
    """
    count = 0
    for ln in output.splitlines():
        if "generate_decoder_manifest.py" not in ln:
            continue
        stripped = ln.lstrip()
        if stripped.startswith("#"):
            continue   # comment inside the recipe
        if stripped.startswith("echo "):
            continue   # echo-of-literal (e.g. the staging-guard error message)
        if "python3 " not in ln:
            continue   # not a python invocation line
        count += 1
    return count


def test_phase_seeds_order():
    out = _dry_run("phase-seeds")
    ok, reason = _order_ok(out)
    assert ok, f"phase-seeds order wrong: {reason}\n---\n{out}"
    assert _gen_line_count(out) == 2, (
        f"generate_decoder_manifest.py appears {_gen_line_count(out)} times in phase-seeds output "
        f"(expected 2: one snapshot loop body, one publish loop body)"
    )


def test_seed_all_demo_data_order():
    out = _dry_run("seed-all-demo-data")
    ok, reason = _order_ok(out)
    assert ok, f"seed-all-demo-data order wrong: {reason}\n---\n{out}"
    assert _gen_line_count(out) == 2, (
        f"generate_decoder_manifest.py appears {_gen_line_count(out)} times in seed-all-demo-data output"
    )


def test_no_generate_and_upload_decoder_manifest_target():
    """`generate-and-upload-decoder-manifest` is retired (T2.5). The Makefile must not call it."""
    env = dict(os.environ)
    for k in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN",
              "AWS_PROFILE", "AWS_DEFAULT_PROFILE"):
        env.pop(k, None)
    result = subprocess.run(
        ["make", "-n", "--no-print-directory", "-C", _DEPLOYMENT_DIR, "generate-and-upload-decoder-manifest"] + _MAKE_FLAGS,
        capture_output=True, text=True, env=env,
    )
    # The target is gone, so `make -n` should exit non-zero with a "No rule to make target"
    # message. That is the shape we want: the target cannot be invoked again.
    assert result.returncode != 0, (
        "generate-and-upload-decoder-manifest still exists — T2.5 was supposed to remove it.\n"
        f"stdout: {result.stdout[-300:]}"
    )
    assert "No rule to make target" in result.stderr or "No rule to make target" in result.stdout, (
        f"Expected 'No rule to make target' for retired target, got:\n"
        f"stderr: {result.stderr[-500:]}\nstdout: {result.stdout[-500:]}"
    )


def test_bootstrap_demo_no_legacy_upload_target():
    """bootstrap-demo must not invoke the retired generate-and-upload-decoder-manifest target.

    Known gap (follow-on, not T2.5 scope): bootstrap-demo's hand-written step 4 still calls
    `seed-fleetwise-templates` directly and SKIPS the D10 chain (seed-vehicle-models,
    seed-decoder-rows, publish-model-manifests, activate-vehicle-models) that phase-seeds
    now runs.  A fresh-env bootstrap-demo will leave the 7 Meridian model manifests unseeded
    and unpublished.  Flagged for the PO as a Makefile follow-on; this test still pins the
    retired-target guard that IS in T2.5's scope.
    """
    out = _dry_run("bootstrap-demo")
    for ln in out.splitlines():
        assert "generate-and-upload-decoder-manifest" not in ln, (
            f"bootstrap-demo still references retired target: {ln!r}"
        )


def test_seed_decoder_rows_applies():
    """seed-decoder-rows must write: without --apply the meridian seeder is a dry run, a fresh deploy's per-model
    partitions get no DBC rows and every model manifest is published with 0 CAN signals (issue
    2026-12-15-fresh-deploy-diag-edge-seeders-read-retired-v3-partition, review c2 C1)."""
    out = _dry_run("seed-decoder-rows")
    lines = [ln for ln in out.splitlines() if "seed_meridian_decoder_manifests.py" in ln and "--with-signal-rows" in ln]
    assert lines, f"seed-decoder-rows doesn't run the meridian seeder:\n{out}"
    assert all("--apply" in ln.split() for ln in lines), f"seed-decoder-rows runs a dry run:\n{lines}"
