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
# Citation resolution (prompt 350): an inventory entry follows its code when lines move
# ---------------------------------------------------------------------------


def resolve_citation_line(lines: list[str], hint: int, needle: str) -> int | None:
    """The 1-based line a citation points at today, or None when it can't be placed.

    ``hint`` is the entry's recorded ``line``; ``needle`` is its ``anchor`` (a distinctive substring of the cited
    code), else its ``match``.
    - The needle occurs within ±3 of ``hint``: ``hint`` (unchanged, the behaviour before anchors).
    - Otherwise, the needle occurs on exactly one line of the file: that line. Code above it moved, so the citation
      follows its own text instead of failing every pointer move (p286, p350).
    - Otherwise (gone, or several candidates and none near ``hint``): None. The caller fails as before.

    A bare ``match`` like "decoderManifest" occurs many times, so entries without an ``anchor`` keep the strict
    ±3 behaviour; only a unique needle can move.
    """
    found = [i + 1 for i, text in enumerate(lines) if needle in text]
    if any(abs(n - hint) <= 3 for n in found):
        return hint
    if len(found) == 1:
        return found[0]
    return None


def resolve_inventory_lines(manifest_readers: dict, repo_roots: dict) -> dict:
    """A copy of fwe_manifest_readers.json with each entry's ``line`` placed by ``resolve_citation_line``.

    An entry that can't be placed keeps its recorded line. That alone would fail nothing (coverage fails only on an
    uncovered grep hit), so a reader written over an anchored line in place would pass as the old entry (review p350
    c1 W2). The copy's ``_placement_problems`` lists, as STOP reasons:
    - an entry whose ``anchor`` doesn't contain its ``match`` (an anchor could otherwise move the entry onto any line);
    - an entry with an ``anchor`` that can't be placed in its file (its code changed: re-read and re-cite it).
    A missing file is not one: it holds no reader (test_citation reports the stale entry).
    Both entry points (``run_guard_for_move``, ``main``) add them to their stop reasons.
    """
    out = dict(manifest_readers)
    problems: list[str] = []
    cache: dict[tuple[str, str], list[str] | None] = {}
    for key in ("readers", "ignored"):
        placed = []
        for entry in manifest_readers.get(key, []):
            e = dict(entry)
            where = f"{key} entry {e.get('repo')}/{e.get('path')}:{e.get('line')}"
            root = repo_roots.get(e.get("repo", ""), "")
            anchor = e.get("anchor")
            if anchor is not None and e["match"] not in anchor:
                problems.append(f"{where}: anchor {anchor!r} does not contain match {e['match']!r}")
            ck = (root, e.get("path", ""))
            if ck not in cache:
                try:
                    with open(os.path.join(root, ck[1]), encoding="utf-8", errors="replace") as fh:
                        cache[ck] = fh.readlines()
                except OSError:
                    cache[ck] = None
            if cache[ck] is not None:
                # A missing file is not a problem here: nothing in it can read the field, and git grep finds no hit
                # there to cover (test_fwe_reader_inventories.test_citation flags the stale entry instead).
                line = resolve_citation_line(cache[ck], e["line"], anchor or e["match"])
                if line is not None:
                    e["line"] = line
                if anchor is not None and (line is None or sum(anchor in t for t in cache[ck]) != 1):
                    problems.append(f"{where}: anchor {anchor!r} is not on exactly one line of the file "
                                    "(the cited code changed): re-read it and re-cite the entry")
            placed.append(e)
        out[key] = placed
    out["_placement_problems"] = problems
    return out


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
    *,
    signal_groups: dict[int, str] | None = None,
    retired: dict[int, int] | None = None,
    catalog_primary_ids: set | None = None,
) -> GuardResult:
    """Evaluate whether moving the pointer for *model* is safe.

    Parameters
    ----------
    model:             model name string.
    powertrain:        model powertrain ("EV", "HYBRID", …).
    target_signal_ids: set[int] of signal IDs the target manifest decodes.
    cars:              list of dicts {vin, liveTier, fuelType, current, observed,
                       buildForProfile?}. ``buildForProfile`` is True when the car's
                       current build was made for its own powertrain profile; False
                       when it was not (a model whose
                       ``powertrain`` differs from the car's profile). An absent key
                       or any value other than ``False`` means no exemption applies.
    readers:           loaded fwe_live_reader_signals.json.
    manifest_readers:  loaded fwe_manifest_readers.json.
    grep_hits:         list of (repo, path, line) tuples.
    target:            optional sync ID string shown in the report.
    signal_groups:     keyword-only. When given (dict[int, str] mapping signal ID →
                       catalog signal_group), ``evaluate`` applies spec
                       2026-12-07-retire-cms-fleet-model § D4's cross-profile exemption:
                       a signal outside the car's own powertrain profile is NOT counted
                       as lost **only when** the car's current build wasn't made for
                       its profile (``buildForProfile`` is explicitly False). Defaults
                       to None → no exemption, keeping today's behaviour. The car's
                       profile is derived here via
                       ``powertrain_profiles.get_profile_for_fuel_type(car["fuelType"])``;
                       any ``ValueError``/``TypeError`` (missing or unknown fuelType,
                       including ``bev`` / ``Electric`` / ``None``) means no exemption
                       for that car. A ``profile`` key on a car dict is ignored —
                       callers can't short-cut the check. Signals in ``alwaysKeep``
                       or in any model's ``keepSignals`` are never exempt (the keep
                       lists exist because the catalog group is wrong for them);
                       signal IDs without a catalog group (901-909) are never exempt.
    retired:           keyword-only. ``{retired_id: canonical_id}`` (VSS 6.1 spec D10,
                       ``retired-ids-6.1.json``). A retired ID the car decodes today whose
                       canonical ID the target decodes is merged, not lost: once the stage's catalog
                       has no primary row for the retired ID (from D7 step 3), the processor emits
                       it under its canonical's field (``FWTelemetryProcessor.emitIdFor``), and the
                       lake writer and LKS remap it too, so the readers see the same field either
                       way. It is listed as ``merged`` in the report. Defaults to None → no merge,
                       keeping today's behaviour.
    catalog_primary_ids: keyword-only. Signal IDs with a primary (non-alias) row in the stage's
                       catalog. A retired ID in this set is never merged (before step 3, or after a
                       step-3 rollback, the processor emits it under its own field; review p258
                       guard c1 W1). None → no merge at all (fail closed: the losses count).

    Returns GuardResult with verdict "PASS" or "STOP".
    """

    reasons: list[str] = []
    lost: dict[str, list[int]] = {}
    gained: dict[str, list[int]] = {}
    merged: dict[str, list[int]] = {}

    # Cross-profile exemption (spec 2026-12-07-retire-cms-fleet-model § D4).
    # Build the never-exempt set and load each powertrain profile's signal_groups
    # only when the caller gave a signal_groups dict (defaults to no exemption).
    # evaluate loads both itself so no caller can omit either input (review cycle 5 W1,
    # cycle 6 S1 made this structural so a bad caller can't short-cut the check).
    _never_exempt_set: set[int] = set()
    _profile_groups_by_label: dict[str, set[str]] = {}
    _fuel_to_profile = None  # lazy
    _get_profile_by_label = None  # lazy
    if signal_groups is not None:
        try:
            from fwe_model_manifest_content import load_config as _load_config  # type: ignore
            from powertrain_profiles import (  # type: ignore
                get_profile as _get_profile_fn,
                get_profile_for_fuel_type as _get_profile_for_fuel_type_fn,
            )
        except Exception as exc:  # noqa: BLE001
            # Never-exempt set is empty + no profile lookup → every signal is treated as
            # today (no cross-profile exemption). Fail closed, loud: name the cause so a
            # missing module can't silently widen the exemption.
            reasons.append(f"cross-profile exemption disabled: {exc}")
        else:
            _fuel_to_profile = _get_profile_for_fuel_type_fn
            _get_profile_by_label = _get_profile_fn
            try:
                _cfg = _load_config()
            except Exception as exc:  # noqa: BLE001
                reasons.append(f"cross-profile exemption disabled: load_config: {exc}")
            else:
                # alwaysKeep ranges
                for start, end in _cfg.get("alwaysKeep", {}).get("ranges", []):
                    _never_exempt_set.update(range(start, end + 1))
                # Every model's keepSignals
                for _spec in _cfg.get("models", {}).values():
                    _never_exempt_set.update(int(s) for s in _spec.get("keepSignals", []))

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

        # Cross-profile exemption inputs for this car (spec D4).
        # Any exception means no exemption — the exempt-set calculation is skipped and
        # every lost signal is counted as it is today. A ``profile`` key on a car dict
        # is deliberately ignored (review cycle 6 S1): evaluate derives it here.
        car_profile_groups: set[str] | None = None
        _build_for_profile = car.get("buildForProfile")
        _apply_cross_profile = (
            signal_groups is not None
            and _fuel_to_profile is not None
            and _get_profile_by_label is not None
            and _build_for_profile is False
        )
        if _apply_cross_profile:
            try:
                _profile_label = _fuel_to_profile(fuel_type)
                car_profile_groups = _profile_groups_by_label.get(_profile_label)
                if car_profile_groups is None:
                    car_profile_groups = set(_get_profile_by_label(_profile_label).signal_groups)
                    _profile_groups_by_label[_profile_label] = car_profile_groups
            except Exception:  # noqa: BLE001  # ValueError, TypeError, KeyError → no exemption
                car_profile_groups = None
                _apply_cross_profile = False

        # Fail closed: every FWE car decodes something, so an empty current set means the read failed. Without this,
        # lost = observed − target, and a car whose manifest couldn't be read would look as if it lost nothing
        # (architect, after the first live run read empty sets for every AZIMUTH car).
        if not current:
            reasons.append(f"car {vin}: current decoded set is empty (manifest not readable); cannot judge its losses")
        car_lost: set = (current | observed) - target_signal_ids
        car_gained: set = target_signal_ids - current
        # VSS 6.1 D10: a retired ID whose canonical the target decodes is merged, not lost.
        car_merged: set = (
            {s for s in car_lost
             if retired.get(s) is not None and retired[s] in target_signal_ids and s not in catalog_primary_ids}
            if retired and catalog_primary_ids is not None else set()
        )
        car_lost -= car_merged
        if car_merged:
            merged[vin] = sorted(car_merged)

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
                # A retired ID with no primary row reaches readers under its canonical's field (D10), so a reader that
                # lists only the canonical still needs it (security review p358 c1 S1).
                _lost_canon = (retired.get(sig_id)
                               if retired and catalog_primary_ids is not None and sig_id not in catalog_primary_ids
                               else None)
                if sig_id not in signals and (_lost_canon is None or _lost_canon not in signals):
                    continue
                # check per-car EV exemption
                exempt_powertrains: list[str] = exempt_pt.get(str(sig_id), [])
                if "EV" in exempt_powertrains and is_ev:
                    continue  # exempted for this car
                # Cross-profile exemption (spec D4). Applies only when the car's current
                # build wasn't made for its profile (buildForProfile is False), the
                # signal has a catalog group, the signal isn't in alwaysKeep/keepSignals,
                # and the signal's group is outside the car's profile.
                # A retired ID (VSS 6.1 D10) has no catalog row of its own: it is judged as its canonical (group and
                # never-exempt), so a pre-rename build losing e.g. 49 (→ 276, state of charge) on an ICE model is
                # exempt exactly when losing 276 would be (v0.6.0 upgrade rehearsal, prompt 358).
                _canon = (retired.get(sig_id)
                          if retired and catalog_primary_ids is not None and sig_id not in catalog_primary_ids
                          else None)
                _grp_id = _canon if _canon is not None else sig_id
                if (
                    _apply_cross_profile
                    and sig_id not in _never_exempt_set
                    and _grp_id not in _never_exempt_set
                    and _grp_id in signal_groups  # must have a catalog group
                    and car_profile_groups is not None
                    and signal_groups[_grp_id] not in car_profile_groups
                ):
                    continue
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
                f"  lost={car_l}  gained={car_g}"
                + (f"  merged(D10)={merged[vin]}" if merged.get(vin) else "")
                + "\n"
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


def _load_retired_map() -> tuple[dict[int, int] | None, str | None]:
    """VSS 6.1 D10 ``{retired_id: canonical_id}`` from the shipped ``retired-ids-6.1.json``; (None, reason) on error."""
    try:
        _lib_dir = str(pathlib.Path(__file__).resolve().parent / "_lib")
        if _lib_dir not in sys.path:
            sys.path.insert(0, _lib_dir)
        import decoder_rows as _decoder_rows  # type: ignore  # noqa: PLC0415

        return _decoder_rows.load_retired(), None
    except Exception as exc:  # noqa: BLE001
        return None, f"retired-ID map (D10) could not be loaded: {exc}"


def _load_primary_ids(clients) -> set | None:
    """IDs with a primary catalog row (``clients.primary_signal_ids()``); None when unavailable → no D10 merge."""
    if not hasattr(clients, "primary_signal_ids"):
        return None
    try:
        ids = set(clients.primary_signal_ids())
    except Exception:  # noqa: BLE001  # fail closed: no merge, the losses count
        return None
    # An empty catalog read is "unavailable", not "no primary rows" (security p258 c1 S2: an empty set would merge
    # every retired ID).
    return ids or None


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

    ``base`` is the decoder manifest base name (e.g. "meridian-azimuth-v1").  ``target_sync_id`` is the sync ID whose MANIFEST
    item supplies the target signal IDs.

    Models that move (spec 2026-12-07-retire-cms-fleet-model § D4): every ACTIVE
    model whose decoderManifestRef == base. There is no baseline: no car moves
    with a base its ACTIVE model doesn't name. A DRAFT model naming the same base
    never hides the ACTIVE models' cars (M22).

    For each such model, calls evaluate() with
    ``clients.target_signal_ids(model, target_sync_id)`` and writes one
    report under ``args.out_dir``.  Returns a combined GuardResult:
      - STOP if any model STOPs (reasons prefixed "[<model>]").
      - STOP if no ACTIVE or DRAFT model names base (M22b).
      - PASS with no car evaluated if only DRAFT models name base (DRAFT models
        have no cars; the add-a-model path, spec D6/D12).
      - STOP if any report write fails (spec D8).
      - STOP if any client call raises GuardReadError.
      - PASS otherwise.

    A combined report is ALWAYS written (even for zero models).

    ``report_md`` lists the per-model report file paths.
    No AWS calls are made outside the ``clients`` interface (MUST 5).
    """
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
    manifest_readers = resolve_inventory_lines(manifest_readers, repo_roots)  # entries follow moved code (p350)

    # Default grep runner
    if grep_runner is None:

        def grep_runner(repo: str, root: str) -> subprocess.CompletedProcess:  # type: ignore[misc]
            return subprocess.run(
                ["git", "-C", root, "grep", "-n", "-w", "decoderManifest"],
                capture_output=True,
                text=True,
            )

    grep_hits, pre_stop_reasons = _collect_grep_hits(repo_roots, manifest_readers, grep_runner)
    pre_stop_reasons = list(pre_stop_reasons) + manifest_readers.get("_placement_problems", [])  # p350 c1 W2

    # VSS 6.1 D10 retired → canonical map (merged IDs are not losses; see evaluate's ``retired``).
    # A load failure is a STOP: without the map every merged ID would be judged lost or, worse, a
    # silently empty map would hide nothing but explain nothing (fail closed, loud).
    _retired, _retired_err = _load_retired_map()
    if _retired_err:
        pre_stop_reasons = list(pre_stop_reasons) + [_retired_err]
    _primary_ids = _load_primary_ids(clients)

    # Load clients' signal_groups (catalog ID → signal_group) for the D4 cross-profile
    # exemption. Fail-closed: when the client doesn't expose signal_groups or the read
    # raises, pass None to evaluate() (no exemption; today's behaviour). Silent on
    # error because "no exemption" IS today's behaviour — test shims that don't wire
    # the catalog read shouldn't STOP the guard, only lose the exemption.
    _signal_groups: dict[int, str] | None = None
    if hasattr(clients, "signal_groups"):
        try:
            _signal_groups = clients.signal_groups()
        except Exception:  # noqa: BLE001
            _signal_groups = None

    # Load the yaml powertrain per model, once (for buildForProfile). A model absent
    # from the yaml gets no entry; its cars go in with buildForProfile unset so the
    # exemption cannot apply to them (spec D4).
    try:
        import yaml as _yaml  # noqa: PLC0415
        _yaml_path = pathlib.Path(__file__).parent.parent / "config" / "fwe_model_manifests.yaml"
        with open(_yaml_path, encoding="utf-8") as _fh:
            _yaml_cfg = _yaml.safe_load(_fh) or {}
        _yaml_powertrain: dict[str, str] = {
            name: spec.get("powertrain")
            for name, spec in _yaml_cfg.get("models", {}).items()
            if isinstance(spec, dict) and spec.get("powertrain")
        }
    except Exception:  # noqa: BLE001
        _yaml_powertrain = {}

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

    models_to_check: list[str] = [m for m, ref in all_active if ref == base]

    # DRAFT models naming base are consulted only when no ACTIVE model does, so a
    # DRAFT mapping never removes an ACTIVE model's cars (M22). A clients object
    # without draft_model_refs, or a failed read, counts as "no DRAFT model" → STOP.
    draft_names: list[str] = []
    draft_errors: list[str] = []
    if not models_to_check:
        if not hasattr(clients, "draft_model_refs"):
            draft_errors.append("[draft] clients missing draft_model_refs")
        else:
            try:
                draft_names = [m for m, ref in clients.draft_model_refs() if ref == base]
            except _GuardReadError as exc:
                draft_errors.append(f"[draft] {exc}")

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

    # MUST 3: no ACTIVE or DRAFT model names base → STOP (always write report)
    if not models_to_check and not draft_names:
        stop_reasons = [f"no ACTIVE or DRAFT model names base {base!r}"] + draft_errors
        stop_md = (
            f"# Move Guard: {base}\n\n"
            f"**Verdict**: STOP\n\n"
            f"## Stop Reasons\n\n"
            + "".join(f"- {r}\n" for r in stop_reasons)
        )
        _write_report(base, stop_md)
        return GuardResult(
            verdict="STOP",
            reasons=stop_reasons,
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
        # D4: buildForProfile applies only when the model is in the yaml with a
        # declared powertrain. The exemption needs this to be explicitly False to
        # fire; a car on a model absent from the yaml gets no `buildForProfile` key,
        # so no exemption.
        _model_pt_yaml: str | None = _yaml_powertrain.get(model)
        for cr in moving_cars_raw:
            vin = cr["vin"]
            car_dict: dict = {
                "vin": vin,
                "liveTier": cr.get("liveTier", False),
                "current": clients.current_signal_ids(vin),
                "observed": clients.observed_signal_ids(vin),
                "fuelType": cr.get("fuelType"),
            }
            if _model_pt_yaml is not None:
                try:
                    from powertrain_profiles import (  # type: ignore
                        get_profile_for_fuel_type as _pft,
                    )
                    _car_profile = _pft(cr.get("fuelType"))
                    car_dict["buildForProfile"] = (_car_profile == _model_pt_yaml)
                except Exception:  # noqa: BLE001
                    # Unknown fuelType → leave key absent (no exemption)
                    pass
            cars.append(car_dict)

        model_result = evaluate(
            model=model,
            powertrain=powertrain,
            target_signal_ids=target_ids,
            cars=cars,
            readers=readers_data,
            manifest_readers=manifest_readers,
            grep_hits=grep_hits,
            target=target_sync_id,
            signal_groups=_signal_groups,
            retired=_retired,
            catalog_primary_ids=_primary_ids,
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
    manifest_readers = resolve_inventory_lines(manifest_readers, repo_roots)  # entries follow moved code (p350)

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
    stop_reasons = list(stop_reasons) + manifest_readers.get("_placement_problems", [])  # p350 c1 W2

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
    _retired, _retired_err = _load_retired_map()
    if _retired_err:
        stop_reasons = list(stop_reasons) + [_retired_err]
    result = evaluate(
        model=model,
        powertrain=powertrain,
        target_signal_ids=target_ids,
        cars=cars,
        readers=readers_data,
        manifest_readers=manifest_readers,
        grep_hits=grep_hits,
        target=target,
        retired=_retired,
        catalog_primary_ids=_load_primary_ids(clients),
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
