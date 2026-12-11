#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""
FWE manifest move guard (2c T3.1a/T3.1b implementation).

evaluate() checks whether moving a model's pointer would cause any live car
to lose a signal that an active reader depends on.
main() wires evaluate() to live AWS reads and writes a report.
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import pathlib
import re
import sys
import subprocess
from dataclasses import dataclass

# ---------------------------------------------------------------------------
# Path-exclusion helpers (MUST 4 — shared with test_fwe_reader_inventories.py)
# ---------------------------------------------------------------------------

_INVENTORY_SELF_PATHS: frozenset[str] = frozenset(
    {
        "deployment/config/fwe_manifest_readers.json",
        "deployment/config/fwe_live_reader_signals.json",
    # The guard itself names the field in its grep pattern (found on the first live run).
    "deployment/scripts/fwe_manifest_move_guard.py",
    }
)

_GREP_EXCLUDE_SUBSTRINGS: tuple[str, ...] = (
    "/tests/",
    "/test/",
    "__tests__",
    # "test_" removed — use _TEST_FILE_RE to match only at the START of a filename
    # so paths like "agents/fi/sql/latest_month.sql" are not wrongly excluded.
    ".test.",
    ".spec.",
    "/.kiro/",
    ".kiro/",
)

# Matches "test_" only at the start of a filename component, e.g. "tests/test_foo.py"
# but NOT "agents/x/latest_month.sql" (which contains "test" in "latest_").
_TEST_FILE_RE = re.compile(r"(^|/)test_[^/]*$")


def is_excluded_path(path: str) -> bool:
    """Return True when a grep-hit path should be excluded from inventory checks.

    Exact-path self-exclusions for the two inventory JSONs are included so the
    guard does not flag its own config files.  Also excludes test directories,
    test files, .kiro directories, and .md files.
    """
    if path in _INVENTORY_SELF_PATHS:
        return True
    for pat in _GREP_EXCLUDE_SUBSTRINGS:
        if pat in path:
            return True
    if _TEST_FILE_RE.search(path):
        return True
    if path.endswith(".md"):
        return True
    return False


# ---------------------------------------------------------------------------
# EV fuel-type check (EventCatalogEvaluator.NO_ENGINE_FUEL_TYPES / isNoEngine)
# Per interfaces.md: "EV" applies to a car iff its fuelType, trimmed and
# lower-cased, is in {"electric", "ev", "bev"}.
# ---------------------------------------------------------------------------

_EV_FUEL_TYPES: frozenset[str] = frozenset({"electric", "ev", "bev"})


def _is_ev_car(fuel_type: str | None) -> bool:
    if fuel_type is None:
        return False
    return fuel_type.strip().lower() in _EV_FUEL_TYPES


# ---------------------------------------------------------------------------
# Data types
# ---------------------------------------------------------------------------


@dataclass
class GuardResult:
    verdict: str    # "PASS" | "STOP"
    reasons: list   # list[str]
    lost: dict      # vin -> sorted list[int]
    gained: dict    # vin -> sorted list[int]
    report_md: str  # markdown report text


# ---------------------------------------------------------------------------
# evaluate()
# ---------------------------------------------------------------------------


def evaluate(
    model: str,
    powertrain: str,
    target_signal_ids: set,
    cars: list,
    readers: dict,
    manifest_readers: dict,
    grep_hits: list,
    target: str | None = None,
) -> GuardResult:
    """Evaluate whether moving the pointer for *model* is safe.

    Parameters
    ----------
    model:             model name string.
    powertrain:        model powertrain ("EV", "HYBRID", …).
    target_signal_ids: set[int] of signal IDs the target manifest decodes.
    cars:              list of dicts {vin, liveTier, fuelType, current, observed}.
    readers:           loaded fwe_live_reader_signals.json.
    manifest_readers:  loaded fwe_manifest_readers.json.
    grep_hits:         list of (repo, path, line) tuples.
    target:            optional sync ID string shown in the report.

    Returns GuardResult with verdict "PASS" or "STOP".
    """

    reasons: list[str] = []
    lost: dict[str, list[int]] = {}
    gained: dict[str, list[int]] = {}

    # S1: a signals inventory with no "readers" key or an empty readers list is an error; fail closed.
    if "readers" not in readers or not readers["readers"]:
        _reason = (
            "signals inventory has no 'readers' list"
            if "readers" not in readers
            else "signals inventory has an empty 'readers' list"
        )
        return GuardResult(
            verdict="STOP",
            reasons=[_reason],
            lost={},
            gained={},
            report_md=(
                f"# Guard Report: {model}\n\n"
                f"**Verdict**: STOP\n\n"
                f"## Stop Reasons\n\n"
                f"- {_reason}\n"
            ),
        )

    mr_readers: list[dict] = manifest_readers.get("readers", [])
    mr_ignored: list[dict] = manifest_readers.get("ignored", [])
    mr_all: list[dict] = mr_readers + mr_ignored

    # --- comparesToLiteral check ----------------------------------------
    for entry in mr_readers:
        if entry.get("comparesToLiteral"):
            reasons.append(
                f"manifest_readers entry {entry['repo']}/{entry['path']}:{entry['line']}"
                f" has comparesToLiteral:true"
            )

    # --- grep-hit coverage check ----------------------------------------
    for repo, path, hit_line in grep_hits:
        covered = any(
            e["repo"] == repo
            and e["path"] == path
            and abs(e["line"] - hit_line) <= 3
            for e in mr_all
        )
        if not covered:
            reasons.append(f"grep hit not covered by inventory: {repo}/{path}:{hit_line}")

    # --- per-car signal analysis ----------------------------------------
    reader_list: list[dict] = readers.get("readers", [])

    for car in cars:
        vin: str = car["vin"]
        current: set = car["current"]
        observed: set = car["observed"]
        fuel_type: str | None = car.get("fuelType")

        # Fail closed: every FWE car decodes something, so an empty current set means the read failed. Without this,
        # lost = observed − target, and a car whose manifest couldn't be read would look as if it lost nothing
        # (architect, after the first live run read empty sets for every AZIMUTH car).
        if not current:
            reasons.append(f"car {vin}: current decoded set is empty (manifest not readable); cannot judge its losses")
        car_lost: set = (current | observed) - target_signal_ids
        car_gained: set = target_signal_ids - current

        if car_lost:
            lost[vin] = sorted(car_lost)
        if car_gained:
            gained[vin] = sorted(car_gained)

        is_ev: bool = _is_ev_car(fuel_type)

        for reader in reader_list:
            signals = reader.get("signals")
            exempt_pt: dict = reader.get("exemptPowertrains", {})

            if signals == "passthrough":
                # passthrough readers never cause a STOP
                continue

            if signals == "*":
                if car_lost:
                    reasons.append(
                        f"reader '{reader['reader']}' has signals='*'"
                        f" and {vin} loses {sorted(car_lost)}"
                    )
                continue

            # signals is a list of ints
            for sig_id in car_lost:
                if sig_id not in signals:
                    continue
                # check per-car EV exemption
                exempt_powertrains: list[str] = exempt_pt.get(str(sig_id), [])
                if "EV" in exempt_powertrains and is_ev:
                    continue  # exempted for this car
                reasons.append(
                    f"reader '{reader['reader']}' requires signal {sig_id}"
                    f" and {vin} (fuelType={fuel_type!r}) loses it"
                )

    verdict: str = "STOP" if reasons else "PASS"

    # --- build report ---------------------------------------------------
    lines: list[str] = [
        f"# Guard Report: {model}\n\n",
        f"**Verdict**: {verdict}  **Powertrain**: {powertrain}",
    ]
    if target is not None:
        lines.append(f"  **Target**: {target}")
    lines.append("\n\n")

    if reasons:
        lines.append("## Stop Reasons\n\n")
        for r in reasons:
            lines.append(f"- {r}\n")
        lines.append("\n")

    # Reader handling summary (Suggestion: T3.1b Accept / D8(3))
    if reader_list:
        lines.append("## Readers\n\n")
        for reader in reader_list:
            signals = reader.get("signals")
            rname = reader.get("reader", "?")
            if signals == "passthrough":
                handling = "passthrough"
            elif signals == "*":
                handling = "*"
            else:
                handling = f"signals={signals!r}"
            lines.append(f"- **{rname}**: {handling}\n")
        lines.append("\n")

    if cars:
        lines.append("## Cars\n\n")
        for car in cars:
            vin = car["vin"]
            live_marker = " *(live-tier)*" if car.get("liveTier") else ""
            car_l = lost.get(vin, [])
            car_g = gained.get(vin, [])
            cur_set = car["current"]
            obs_set = car["observed"]
            capped = getattr(obs_set, "capped", False)
            capped_marker = " **capped**" if capped else ""
            lines.append(
                f"- **{vin}**{live_marker}"
                f"  current_count={len(cur_set)}"
                f"  observed_count={len(obs_set)}{capped_marker}"
                f"  lost={car_l}  gained={car_g}\n"
            )
        lines.append("\n")

    if grep_hits:
        lines.append("## Grep Hits\n\n")
        for repo, path, hit_line in grep_hits:
            covered = any(
                e["repo"] == repo
                and e["path"] == path
                and abs(e["line"] - hit_line) <= 3
                for e in mr_all
            )
            status = "covered" if covered else "UNCOVERED"
            lines.append(f"- {repo}/{path}:{hit_line} [{status}]\n")
        lines.append("\n")

    report_md = "".join(lines)
    return GuardResult(
        verdict=verdict,
        reasons=reasons,
        lost=lost,
        gained=gained,
        report_md=report_md,
    )


# ---------------------------------------------------------------------------
# _BASELINE_DECODER_MANIFEST — matches FWE_BASELINE_DECODER_MANIFEST env / spec D2
# ---------------------------------------------------------------------------

_BASELINE_DECODER_MANIFEST: str = os.environ.get(
    "FWE_BASELINE_DECODER_MANIFEST", "cms-fleet-v3"
)


# ---------------------------------------------------------------------------
# _load_guard_configs() — shared by run_guard_for_move and main
# ---------------------------------------------------------------------------


def _load_guard_configs() -> tuple[dict, dict]:
    """Load fwe_manifest_readers.json and fwe_live_reader_signals.json from deployment/config.

    Returns (manifest_readers, readers_data).
    """
    _config_dir = pathlib.Path(__file__).parent.parent / "config"
    with open(_config_dir / "fwe_manifest_readers.json", encoding="utf-8") as fh:
        manifest_readers: dict = json.load(fh)
    with open(_config_dir / "fwe_live_reader_signals.json", encoding="utf-8") as fh:
        readers_data: dict = json.load(fh)
    return manifest_readers, readers_data


# ---------------------------------------------------------------------------
# _collect_grep_hits() — shared grep runner logic
# ---------------------------------------------------------------------------


def _collect_grep_hits(
    repo_roots: dict,
    manifest_readers: dict,
    grep_runner,
) -> tuple[list[tuple[str, str, int]], list[str]]:
    """Run grep in each available repo root; return (hits, stop_reasons).

    stop_reasons is non-empty when any repo grep exits abnormally.
    """
    stop_reasons: list[str] = []
    grep_hits: list[tuple[str, str, int]] = []

    for repo, root in repo_roots.items():
        if not os.path.isdir(root):
            stop_reasons.append(f"missing root for repo '{repo}': {root!r}")
            continue

        result = grep_runner(repo, root)

        if result.returncode not in (0, 1):
            stop_reasons.append(
                f"grep in repo '{repo}' exited {result.returncode}"
                f" (expected 0 or 1); stderr: {result.stderr.strip()!r}"
            )
            continue
        if result.stderr:
            stop_reasons.append(
                f"grep in repo '{repo}' exited {result.returncode}"
                f" with stderr: {result.stderr.strip()!r}"
            )
            continue

        for raw in result.stdout.splitlines():
            parts = raw.split(":", 2)
            if len(parts) < 2:
                continue
            path, lineno_str = parts[0], parts[1]
            try:
                lineno = int(lineno_str)
            except ValueError:
                continue
            if not is_excluded_path(path):
                grep_hits.append((repo, path, lineno))

    return grep_hits, stop_reasons


# ---------------------------------------------------------------------------
# run_guard_for_move()
# ---------------------------------------------------------------------------


def run_guard_for_move(
    base: str,
    target_sync_id: str,
    *,
    args,
    clients=None,
    grep_runner=None,
) -> GuardResult:
    """Guard all ACTIVE models that move with *base*'s pointer (T3.2a).

    ``base`` is the decoder manifest base name (e.g. "cms-fleet-v3",
    "meridian-azimuth-v1").  ``target_sync_id`` is the sync ID whose MANIFEST
    item supplies the target signal IDs.

    Models that move:
      - Every ACTIVE model whose decoderManifestRef == base.
      - For the baseline only: also every ACTIVE model whose ref has no
        published pointer (they fall back to the baseline, spec D2).
      - For the baseline only: also VINs that resolve to no ACTIVE model
        (clients.fallback_cars()), evaluated as a synthetic group (W2).

    For each such model, calls evaluate() with
    ``clients.target_signal_ids(model, target_sync_id)`` and writes one
    report under ``args.out_dir``.  Returns a combined GuardResult:
      - STOP if any model STOPs (reasons prefixed "[<model>]").
      - STOP if no model maps to base and base is not the baseline.
      - STOP if any report write fails (spec D8).
      - STOP if any client call raises GuardReadError.
      - PASS otherwise.

    A combined report is ALWAYS written (even for zero models).

    ``report_md`` lists the per-model report file paths.
    No AWS calls are made outside the ``clients`` interface (MUST 5).
    """
    is_baseline = (base == _BASELINE_DECODER_MANIFEST)

    # Try to import GuardReadError for explicit catch; fall back to RuntimeError.
    try:
        from fwe_manifest_move_guard_clients import GuardReadError as _GuardReadError  # type: ignore
    except ImportError:
        _GuardReadError = RuntimeError  # type: ignore[misc,assignment]

    # Lazy import clients (no AWS outside clients)
    if clients is None:
        try:
            from fwe_manifest_move_guard_clients import build_clients  # type: ignore
            clients = build_clients(args)
        except Exception as exc:
            return GuardResult(
                verdict="STOP",
                reasons=[f"failed to build clients: {exc}"],
                lost={},
                gained={},
                report_md=f"# Move Guard: {base}\n\n**Verdict**: STOP\n\n- failed to build clients: {exc}\n",
            )

    # Repo roots
    _script_dir = pathlib.Path(__file__).parent
    _repo_root = _script_dir.parent.parent
    repo_roots: dict[str, str] = {
        "cms": os.environ.get("CMS_ROOT", str(_repo_root)),
        "adp": os.environ.get("ADP_ROOT", os.path.expanduser("~/automotive-data-platform-on-aws")),
        "avx": os.environ.get(
            "AVX_ROOT",
            os.path.expanduser("~/guidance-for-connected-vehicle-experience-on-aws"),
        ),
    }

    # Load inventory config (file I/O only — no AWS)
    manifest_readers, readers_data = _load_guard_configs()

    # Default grep runner
    if grep_runner is None:

        def grep_runner(repo: str, root: str) -> subprocess.CompletedProcess:  # type: ignore[misc]
            return subprocess.run(
                ["git", "-C", root, "grep", "-n", "-w", "decoderManifest"],
                capture_output=True,
                text=True,
            )

    grep_hits, pre_stop_reasons = _collect_grep_hits(repo_roots, manifest_readers, grep_runner)

    # Determine which models move with this base
    try:
        all_active = clients.active_model_refs()  # [(model_name, ref | None)]
    except _GuardReadError as exc:
        return GuardResult(
            verdict="STOP",
            reasons=[str(exc)],
            lost={},
            gained={},
            report_md=f"# Move Guard: {base}\n\n**Verdict**: STOP\n\n- {exc}\n",
        )

    models_to_check: list[str] = []
    for model_name, ref in all_active:
        if ref == base:
            models_to_check.append(model_name)
        elif is_baseline and (ref is None or not clients.has_published_pointer(ref)):
            # This model falls back to the baseline (spec D2: "<ref> not published")
            models_to_check.append(model_name)

    # out_dir for reports (used in both the early-STOP case and the loop)
    out_dir = pathlib.Path(args.out_dir)
    utc_base = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")

    def _write_report(name: str, md: str) -> str | None:
        """Write a per-model report; return path string or None on failure."""
        try:
            out_dir.mkdir(parents=True, exist_ok=True)
            rp = out_dir / f"guard-{name}-{utc_base}.md"
            rp.write_text(md, encoding="utf-8")
            return str(rp)
        except Exception:  # noqa: BLE001
            return None

    # MUST 3 / W2: non-baseline with no model mapping → STOP (always write report)
    if not models_to_check and not is_baseline:
        stop_md = (
            f"# Move Guard: {base}\n\n"
            f"**Verdict**: STOP\n\n"
            f"## Stop Reasons\n\n"
            f"- no ACTIVE model maps to base {base!r}\n"
        )
        _write_report(base, stop_md)
        return GuardResult(
            verdict="STOP",
            reasons=[f"no ACTIVE model maps to base {base!r}"],
            lost={},
            gained={},
            report_md=stop_md,
        )

    # Evaluate each model and write its report
    all_reasons: list[str] = list(pre_stop_reasons)
    all_lost: dict[str, list] = {}
    all_gained: dict[str, list] = {}
    report_paths: list[str] = []

    for model in models_to_check:
        try:
            target_ids: set = clients.target_signal_ids(model, target_sync_id)
            powertrain: str = clients.powertrain(model)
            moving_cars_raw: list = clients.moving_cars(model)
        except _GuardReadError as exc:
            all_reasons.append(f"[{model}] {exc}")
            continue

        cars: list[dict] = []
        for cr in moving_cars_raw:
            vin = cr["vin"]
            cars.append(
                {
                    "vin": vin,
                    "liveTier": cr.get("liveTier", False),
                    "current": clients.current_signal_ids(vin),
                    "observed": clients.observed_signal_ids(vin),
                    "fuelType": cr.get("fuelType"),
                }
            )

        model_result = evaluate(
            model=model,
            powertrain=powertrain,
            target_signal_ids=target_ids,
            cars=cars,
            readers=readers_data,
            manifest_readers=manifest_readers,
            grep_hits=grep_hits,
            target=target_sync_id,
        )

        # Write per-model report (MUST 4 — report write failure is a STOP)
        report_path = _write_report(model, model_result.report_md)
        if report_path is None:
            return GuardResult(
                verdict="STOP",
                reasons=[f"[{model}] could not write report to {out_dir}"],
                lost={},
                gained={},
                report_md=(
                    f"# Move Guard: {base}\n\n"
                    f"**Verdict**: STOP\n\n"
                    f"## Stop Reasons\n\n"
                    f"- [{model}] could not write report to {out_dir}\n"
                ),
            )
        report_paths.append(report_path)

        if model_result.verdict == "STOP":
            for reason in model_result.reasons:
                all_reasons.append(f"[{model}] {reason}")
        all_lost.update(model_result.lost)
        all_gained.update(model_result.gained)

    # W2: for baseline, also evaluate cars with no ACTIVE model (fallback_cars)
    if is_baseline and not hasattr(clients, "fallback_cars"):
        all_reasons.append("[fallback] clients missing required fallback_cars method for baseline move")
    elif is_baseline:
        try:
            fb_cars_raw: list = clients.fallback_cars()
        except _GuardReadError as exc:
            all_reasons.append(f"[fallback] {exc}")
            fb_cars_raw = None  # type: ignore[assignment]

        if fb_cars_raw is not None and fb_cars_raw:
            fb_cars: list[dict] = []
            for cr in fb_cars_raw:
                vin = cr["vin"]
                fb_cars.append(
                    {
                        "vin": vin,
                        "liveTier": cr.get("liveTier", False),
                        "current": clients.current_signal_ids(vin),
                        "observed": clients.observed_signal_ids(vin),
                        "fuelType": cr.get("fuelType"),
                    }
                )
            # Use target from baseline model's target_signal_ids; powertrain UNKNOWN
            # (no model → treat exemptions as not applying via fuelType from vehicle data)
            try:
                fb_target_ids: set = clients.target_signal_ids(base, target_sync_id)
            except _GuardReadError as exc:
                all_reasons.append(f"[fallback] {exc}")
                fb_target_ids = set()

            fb_result = evaluate(
                model=f"{base}-fallback",
                powertrain="UNKNOWN",
                target_signal_ids=fb_target_ids,
                cars=fb_cars,
                readers=readers_data,
                manifest_readers=manifest_readers,
                grep_hits=grep_hits,
                target=target_sync_id,
            )
            report_path = _write_report(f"{base}-fallback", fb_result.report_md)
            if report_path is None:
                return GuardResult(
                    verdict="STOP",
                    reasons=[f"[{base}-fallback] could not write report to {out_dir}"],
                    lost={},
                    gained={},
                    report_md=(
                        f"# Move Guard: {base}\n\n"
                        f"**Verdict**: STOP\n\n"
                        f"## Stop Reasons\n\n"
                        f"- [{base}-fallback] could not write report to {out_dir}\n"
                    ),
                )
            report_paths.append(report_path)
            if fb_result.verdict == "STOP":
                for reason in fb_result.reasons:
                    all_reasons.append(f"[{base}-fallback] {reason}")
            all_lost.update(fb_result.lost)
            all_gained.update(fb_result.gained)

    final_verdict = "STOP" if all_reasons else "PASS"

    # Build combined report_md listing per-model report paths (MUST 4)
    combined_lines: list[str] = [
        f"# Move Guard: {base}\n\n",
        f"**Verdict**: {final_verdict}  **Target**: {target_sync_id}\n\n",
    ]
    if all_reasons:
        combined_lines.append("## Stop Reasons\n\n")
        for r in all_reasons:
            combined_lines.append(f"- {r}\n")
        combined_lines.append("\n")
    combined_lines.append("## Per-Model Reports\n\n")
    for p in report_paths:
        combined_lines.append(f"- {p}\n")
    if not report_paths:
        combined_lines.append("*(no models evaluated)*\n")

    combined_md = "".join(combined_lines)

    # W2: always write a combined report, including for zero models
    combined_report_path = _write_report(f"{base}-combined", combined_md)
    if combined_report_path is None:
        return GuardResult(
            verdict="STOP",
            reasons=[f"[{base}-combined] could not write report to {out_dir}"],
            lost={},
            gained={},
            report_md=(
                f"# Move Guard: {base}\n\n"
                f"**Verdict**: STOP\n\n"
                f"## Stop Reasons\n\n"
                f"- [{base}-combined] could not write report to {out_dir}\n"
            ),
        )
    report_paths.append(combined_report_path)

    return GuardResult(
        verdict=final_verdict,
        reasons=all_reasons,
        lost=all_lost,
        gained=all_gained,
        report_md=combined_md,
    )


# ---------------------------------------------------------------------------
# main()
# ---------------------------------------------------------------------------


def main(argv=None, grep_runner=None, clients=None) -> int:
    """Entry point for the guard CLI.  Exit 0 = PASS, 2 = STOP.

    grep_runner(repo, root) -> subprocess.CompletedProcess
        exit 0 = hits in stdout; exit 1 = no hits; anything else = STOP.
        stderr on exit 0 or 1 = STOP naming the repo and exit code.

    clients provides: moving_cars, current_signal_ids, observed_signal_ids,
        target_signal_ids, powertrain.  When None, lazily imported from
        fwe_manifest_move_guard_clients.build_clients(args).
    """
    p = argparse.ArgumentParser(prog="fwe_manifest_move_guard")
    p.add_argument("--model", required=True)
    p.add_argument("--stage")
    p.add_argument("--region")
    _t = p.add_mutually_exclusive_group(required=True)
    _t.add_argument("--target-local", action="store_true")
    _t.add_argument("--target")
    p.add_argument("--out-dir", default="live-check")
    args = p.parse_args(argv)

    # Lazy import clients ------------------------------------------------
    if clients is None:
        try:
            from fwe_manifest_move_guard_clients import build_clients  # type: ignore
            clients = build_clients(args)
        except Exception as exc:
            print(f"Failed to import or build clients: {exc}")
            return 2

    # Repo roots ---------------------------------------------------------
    _script_dir = pathlib.Path(__file__).parent
    _repo_root = _script_dir.parent.parent  # deployment/scripts → deployment → repo root

    repo_roots: dict[str, str] = {
        "cms": os.environ.get("CMS_ROOT", str(_repo_root)),
        "adp": os.environ.get(
            "ADP_ROOT", os.path.expanduser("~/automotive-data-platform-on-aws")
        ),
        "avx": os.environ.get(
            "AVX_ROOT",
            os.path.expanduser("~/guidance-for-connected-vehicle-experience-on-aws"),
        ),
    }

    # Load inventory files (shared helper) -------------------------------
    manifest_readers, readers_data = _load_guard_configs()

    # W3: validate model is known (in active_model_refs or fwe_model_manifests.yaml) -
    model: str = args.model
    known_models: set[str] = set()
    if hasattr(clients, "active_model_refs"):
        try:
            known_models |= {m for m, _ in clients.active_model_refs()}
        except Exception:  # noqa: BLE001
            pass
    # Also check the yaml config
    try:
        import yaml as _yaml  # noqa: PLC0415
        _yaml_path = pathlib.Path(__file__).parent.parent / "config" / "fwe_model_manifests.yaml"
        with open(_yaml_path, encoding="utf-8") as _fh:
            _yaml_cfg = _yaml.safe_load(_fh)
        known_models |= set(_yaml_cfg.get("models", {}).keys())
    except Exception:  # noqa: BLE001
        pass
    if not known_models:
        print("ERROR: could not determine known models (both active_model_refs and yaml config failed)", file=sys.stderr)
        return 2
    if model not in known_models:
        print(f"ERROR: model {model!r} is not in active_model_refs or fwe_model_manifests.yaml", file=sys.stderr)
        return 2

    # Default grep runner ------------------------------------------------
    if grep_runner is None:

        def grep_runner(repo: str, root: str) -> subprocess.CompletedProcess:  # type: ignore[misc]
            return subprocess.run(
                ["git", "-C", root, "grep", "-n", "-w", "decoderManifest"],
                capture_output=True,
                text=True,
            )

    # Run grep in each available repo (shared helper) --------------------
    grep_hits, stop_reasons = _collect_grep_hits(repo_roots, manifest_readers, grep_runner)

    # Collect car data via clients ---------------------------------------
    target: str | None = args.target if not args.target_local else "local"

    powertrain: str = clients.powertrain(model)
    moving_cars_raw: list = clients.moving_cars(model)
    target_ids: set = clients.target_signal_ids(model, target)

    # W3: empty target set → STOP
    if not target_ids:
        print(f"ERROR: target signal set is empty for model {model!r} (target={target!r})", file=sys.stderr)
        return 2

    cars: list[dict] = []
    for cr in moving_cars_raw:
        vin = cr["vin"]
        cars.append(
            {
                "vin": vin,
                "liveTier": cr.get("liveTier", False),
                "current": clients.current_signal_ids(vin),
                "observed": clients.observed_signal_ids(vin),
                "fuelType": cr.get("fuelType"),
            }
        )

    # Evaluate -----------------------------------------------------------
    result = evaluate(
        model=model,
        powertrain=powertrain,
        target_signal_ids=target_ids,
        cars=cars,
        readers=readers_data,
        manifest_readers=manifest_readers,
        grep_hits=grep_hits,
        target=target,
    )

    # Merge pre-evaluate stop reasons ------------------------------------
    if stop_reasons:
        final_verdict = "STOP"
        extra = "\n".join(f"- {r}" for r in stop_reasons)
        report_md = (
            f"# Guard Report: {model}\n\n"
            f"**Verdict**: STOP\n\n"
            f"## Stop Reasons (pre-evaluate)\n\n{extra}\n\n"
            + result.report_md
        )
    else:
        final_verdict = result.verdict
        report_md = result.report_md

    # Write report -------------------------------------------------------
    out_dir = pathlib.Path(args.out_dir)
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
        utc_str = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        report_path = out_dir / f"guard-{model}-{utc_str}.md"
        report_path.write_text(report_md, encoding="utf-8")
    except Exception as exc:  # noqa: BLE001
        # Spec D8: every move leaves a guard record. No record, no move (architect fix after T3.1-1: was swallowed).
        print(f"ERROR: could not write the guard report to {out_dir}: {exc}", file=sys.stderr)
        return 2
    print(f"guard {final_verdict}: report {report_path}")

    return 0 if final_verdict == "PASS" else 2


if __name__ == "__main__":
    sys.exit(main())
