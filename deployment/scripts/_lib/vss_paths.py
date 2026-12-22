# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""VSS path table loaders and old-path boundary matcher.

Spec: .kiro/specs/2026-12-07-vss-6-1-signal-alignment/spec.md § D5
      ("The renames file", "Path boundaries")
Task: T3.1c
"""

from __future__ import annotations

import json
import logging
import functools
import re
import subprocess
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

# Resolved from this module's own location — no cwd dependence.
VSS_DIR: Path = Path(__file__).resolve().parent.parent.parent / "config" / "vss"

SCAN_SUFFIXES = (
    ".json", ".dbc", ".yaml", ".yml",
    ".py", ".java", ".ts", ".tsx", ".swift",
)


# ---------------------------------------------------------------------------
# Table loaders
# ---------------------------------------------------------------------------

def load_renames(path: Path | None = None) -> dict[str, str]:
    """Load and validate ``renames-6.1.json``.

    Validation rules:
    - Every key and value is a str starting ``Vehicle.``
    - No key maps to itself
    - No value is also a key (no chains: A → B, B → C)

    Returns the full dict.  Raises ``ValueError`` on any violation.
    """
    p = Path(path) if path is not None else VSS_DIR / "renames-6.1.json"
    with open(p) as fh:
        data: dict[str, str] = json.load(fh)

    for k, v in data.items():
        if not isinstance(k, str) or not k.startswith("Vehicle."):
            raise ValueError(f"renames key is not a Vehicle. path: {k!r}")
        if not isinstance(v, str) or not v.startswith("Vehicle."):
            raise ValueError(
                f"renames value is not a Vehicle. path: {v!r} (key {k!r})"
            )
        if k == v:
            raise ValueError(f"renames key maps to itself: {k!r}")

    keys = set(data.keys())
    for k, v in data.items():
        if v in keys:
            raise ValueError(
                f"renames chain: {k!r} → {v!r}, but {v!r} is also a key"
            )

    return data


def load_retired_ids(path: Path | None = None) -> dict[str, str]:
    """Load and validate ``retired-ids-6.1.json``.

    Returns the inner ``retired`` dict (str → str, digit strings only).

    Validation rules:
    - Keys and values are digit strings
    - No key equals its value
    - No value is itself a retired key (no chains)

    Raises ``ValueError`` on any violation.
    """
    p = Path(path) if path is not None else VSS_DIR / "retired-ids-6.1.json"
    with open(p) as fh:
        data = json.load(fh)

    # Support both bare flat dicts and the {"about": ..., "retired": {...}} wrapper.
    retired: dict[str, str] = data.get("retired", data)

    for k, v in retired.items():
        if not isinstance(k, str) or not k.isdigit():
            raise ValueError(f"retired key is not a digit string: {k!r}")
        if not isinstance(v, str) or not v.isdigit():
            raise ValueError(
                f"retired value is not a digit string: {v!r} (key {k!r})"
            )
        if k == v:
            raise ValueError(f"retired id maps to itself: {k!r}")

    retired_keys = set(retired.keys())
    for k, v in retired.items():
        if v in retired_keys:
            raise ValueError(
                f"retired chain: {k!r} → {v!r}, but {v!r} is itself a retired key"
            )

    return retired


def load_conversions(path: Path | None = None) -> dict[str, Any]:
    """Load and validate ``conversions-6.1.json``.

    Validation rules per entry:
    - ``factor`` is a non-zero number
    - ``offset`` is a number
    - ``from_unit != to_unit``

    Returns the full dict.  Raises ``ValueError`` on any violation.
    """
    p = Path(path) if path is not None else VSS_DIR / "conversions-6.1.json"
    with open(p) as fh:
        data: dict[str, Any] = json.load(fh)

    for k, v in data.items():
        factor = v.get("factor")
        offset = v.get("offset")
        from_unit = v.get("from_unit")
        to_unit = v.get("to_unit")

        if not isinstance(factor, (int, float)) or isinstance(factor, bool):
            raise ValueError(
                f"conversions[{k!r}].factor is not a number: {factor!r}"
            )
        if factor == 0:
            raise ValueError(f"conversions[{k!r}].factor is zero")
        if not isinstance(offset, (int, float)) or isinstance(offset, bool):
            raise ValueError(
                f"conversions[{k!r}].offset is not a number: {offset!r}"
            )
        if from_unit == to_unit:
            raise ValueError(
                f"conversions[{k!r}].from_unit == to_unit: {from_unit!r}"
            )

    return data


def load_value_maps(path: Path | None = None) -> dict[str, Any]:
    """Load and validate ``value-maps-6.1.json``.

    Drops the top-level ``about`` key before returning.

    Validation rules per entry:
    - ``kind == "map"``
    - ``map`` is non-empty

    Returns the filtered dict.  Raises ``ValueError`` on any violation.
    """
    p = Path(path) if path is not None else VSS_DIR / "value-maps-6.1.json"
    with open(p) as fh:
        data: dict[str, Any] = json.load(fh)

    data = {k: v for k, v in data.items() if k != "about"}

    for k, v in data.items():
        if v.get("kind") != "map":
            raise ValueError(
                f"value_maps[{k!r}].kind is not 'map': {v.get('kind')!r}"
            )
        if not v.get("map"):
            raise ValueError(f"value_maps[{k!r}].map is empty or missing")

    return data


def load_renames_by_id(
    path: Path | None = None,
    renames: dict[str, str] | None = None,
    retired: dict[str, str] | None = None,
) -> dict[str, dict]:
    """Load ``renames-by-id-6.1.json`` and check it against the renames file and the retired IDs.

    The table keys by signal ID as it is before the migration: ``{"<id>": {"old", "new", "retired_to"?}}`` for every
    ID whose path changes or which is retired (generated by the spec folder's ``renames_by_id.py``). It carries no
    path the renames file doesn't, so ``renames-6.1.json`` stays the one table of old paths (spec D5); this one only
    says which old path belonged to which ID, which the renames file can't once D10 merges several old paths into one
    new path. Checked (review g3a cycle 1 W3): every entry has ``old`` and ``new``; every entry whose path changes
    agrees with the renames file; every renames key is some entry's ``old``; ``retired_to`` equals the retired-IDs
    table both ways. Raises ``ValueError`` on any violation.
    """
    p = Path(path) if path is not None else VSS_DIR / "renames-by-id-6.1.json"
    with open(p) as fh:
        by_id: dict[str, dict] = json.load(fh)
    renames = load_renames() if renames is None else renames
    retired = load_retired_ids() if retired is None else retired

    olds: set[str] = set()
    for sid, e in by_id.items():
        if not str(sid).isdigit():
            raise ValueError(f"renames-by-id key is not a digit string: {sid!r}")
        if not isinstance(e, dict) or not e.get("old") or not e.get("new"):
            raise ValueError(f"renames-by-id[{sid!r}] lacks old or new")
        olds.add(e["old"])
        if e["old"] != e["new"] and renames.get(e["old"]) != e["new"]:
            raise ValueError(
                f"renames-by-id[{sid!r}]: {e['old']!r} -> {e['new']!r} disagrees with renames-6.1.json "
                f"({renames.get(e['old'])!r})"
            )
        if "retired_to" in e and retired.get(sid) != e["retired_to"]:
            raise ValueError(f"renames-by-id[{sid!r}].retired_to {e['retired_to']!r} != retired-ids {retired.get(sid)!r}")
        if "retired_to" not in e and sid in retired:
            raise ValueError(f"renames-by-id[{sid!r}] has no retired_to but retired-ids retires it")
    missing_keys = sorted(set(renames) - olds)
    if missing_keys:
        raise ValueError(f"renames keys with no renames-by-id entry: {missing_keys[:5]} ({len(missing_keys)})")
    missing_retired = sorted(set(retired) - set(by_id), key=int)
    if missing_retired:
        raise ValueError(f"retired IDs with no renames-by-id entry: {missing_retired[:5]}")
    return by_id


def retired_old_paths(
    renames: dict[str, str] | None = None,
    by_id: dict[str, dict] | None = None,
    retired: dict[str, str] | None = None,
) -> dict[str, str]:
    """``{old path: signal ID}`` for the retired IDs' old paths (the 68 IDs D10 merges into a canonical; T3.9).

    Since T3.9 every rename applies in the writers (``load_renames()``); this set only names which old paths belonged
    to a retired ID, e.g. for the no-old-path scan's remaining exemption and for tests of the merged decoder rows.
    """
    renames = load_renames() if renames is None else renames
    retired = load_retired_ids() if retired is None else retired
    by_id = load_renames_by_id(renames=renames, retired=retired) if by_id is None else by_id
    out: dict[str, str] = {}
    for sid, e in by_id.items():
        if sid in retired and e["old"] in renames:
            out.setdefault(e["old"], sid)
    return out


# ---------------------------------------------------------------------------
# Matcher
# ---------------------------------------------------------------------------

@functools.lru_cache(maxsize=8)
def _cached_pattern(old_paths: tuple[str, ...]) -> re.Pattern[str]:
    return _build_pattern(list(old_paths))


def _build_pattern(old_paths: list[str]) -> re.Pattern[str]:
    """Build a compiled regex for boundary-aware old-path matching.

    Sorts paths longest-first so the alternation prefers the longer match when
    two paths are prefixes of each other (e.g. CoolantTemp / CoolantTemperature).
    """
    sorted_paths = sorted(old_paths, key=len, reverse=True)
    alternation = "|".join(re.escape(p) for p in sorted_paths)
    # Lookbehind: not preceded by [A-Za-z0-9_]
    # Lookaheads:
    #   not followed by [A-Za-z0-9_]
    #   not followed by . then [A-Za-z0-9_]  (blocks .Max, .Lateral, …)
    # A trailing sentence dot ("Vehicle.Speed.") still matches because "."
    # alone does NOT satisfy ".[A-Za-z0-9_]".
    pattern = (
        r"(?<![A-Za-z0-9_])"
        r"(" + alternation + r")"
        r"(?![A-Za-z0-9_])"
        r"(?!\.[A-Za-z0-9_])"
    )
    return re.compile(pattern)


def find_old_paths(text: str, old_paths: list[str]) -> list[tuple[int, str]]:
    """Find old VSS path occurrences in *text* using D5 boundary rules.

    Returns a list of ``(start_offset, old_path)`` tuples (one per match,
    ordered by position in *text*).

    Boundary rules (D5 "Path boundaries"):
    - Not preceded by ``[A-Za-z0-9_]``
    - Not followed by ``[A-Za-z0-9_]``
    - Not followed by ``.`` then ``[A-Za-z0-9_]`` — so ``Vehicle.Speed.Max``
      does **not** match ``Vehicle.Speed``, but ``Vehicle.Speed.`` (sentence
      end) **does**.

    When two old paths could match at the same position (one is a prefix of
    the other), only the longest one that satisfies the boundary rule is
    reported; the shorter one is never reported inside the longer.
    """
    if not old_paths:
        return []
    pat = _cached_pattern(tuple(old_paths))
    return [(m.start(1), m.group(1)) for m in pat.finditer(text)]


def rename_capture(obj: Any, renames: dict[str, str] | None = None) -> Any:
    """A copy of a JSON-shaped pre-rename capture with each old path, in any string or dict key, replaced by D5's
    matcher (so ``SIGNAL_DECODER#<old>`` becomes ``SIGNAL_DECODER#<new>`` too). ``renames`` defaults to
    ``load_renames()``: every rename, which is what the writers carry since T3.9 merged the retired IDs. Tests that
    compare a writer with a staging capture use it (review g3c1 cycle 1 W1), so no capture consumer re-implements the
    walk.
    """
    renames = load_renames() if renames is None else renames
    if not renames:
        return obj
    pat = _cached_pattern(tuple(renames))

    def walk(x: Any) -> Any:
        if isinstance(x, str):
            return pat.sub(lambda m: renames[m.group(1)], x) if "Vehicle." in x else x
        if isinstance(x, dict):
            return {walk(k): walk(v) for k, v in x.items()}
        if isinstance(x, list):
            return [walk(v) for v in x]
        if isinstance(x, tuple):
            return tuple(walk(v) for v in x)
        return x

    return walk(obj)


def merge_capture_rows(rows: list[dict]) -> list[dict]:
    """A pre-rename capture's decoder rows after VSS 6.1 renames and D10's merges, derived from the config files alone.

    The rule is ``vss_rename.plan_decoder``'s (review g3d2 S2, F3), per canonical ID C:
    - a retired row whose C has its own row is dropped (C's row stays);
    - retired rows of C with no row of C are dropped, however many there are: what the model-partition seed
      writers do (``signal_set`` takes an ID's group from its primary row, so a model whose profile lacks C's group
      never gets C; an EV model's captured 53/260 of 250), which ``tests/test_retire_model_rows_parity.py``
      compares per model;
    - ``decoder_from`` (``cleanup-6.1.json``): the named retired row is C's decoder under C's ID and path, and C's
      own row is dropped (with C's row absent too); with that retired row absent, C's own row stays.
    Then every FQN (and the sk built from it) moves by the full renames file. The input is not modified.
    """
    retired = {int(k): int(v) for k, v in load_retired_ids().items()}
    with open(VSS_DIR / "cleanup-6.1.json") as fh:
        source_of = {int(k): int(v) for k, v in json.load(fh)["decoder_from"].items()}     # canonical -> retired
    present = {int(r["signalId"]) for r in rows}
    out = []
    for r in rows:
        sid = int(r["signalId"])
        canon = retired.get(sid)
        if canon is None:
            if source_of.get(sid) in present:
                continue                                # replaced by the retired row it decodes from
            out.append(r)
            continue
        if source_of.get(canon) != sid:
            continue                                    # merged away: C's own row stays, or no row of C
        out.append(dict(r, signalId=type(r["signalId"])(canon)))
    out = rename_capture(out, renames=load_renames())
    for r in out:
        r["sk"] = "SIGNAL_DECODER#" + r["fullyQualifiedName"]
    return out


def merge_catalog_rows(rows: list[dict]) -> list[dict]:
    """A pre-rename capture's signal-catalog rows after D10's merges and the VSS 6.1 renames.

    A row whose ``signal_id`` is a retired ID becomes an alias row of its canonical: ``signal_id`` and
    ``alias_of_signal_id`` take the canonical's ID (an int stays an int, a str a str); then every
    path moves by the full renames file. Rows are kept (the catalog lists signals, not decoders). The input is not
    modified.
    """
    retired = load_retired_ids()
    out = []
    for r in rows:
        sid = r.get("signal_id")
        if sid is not None and not isinstance(sid, bool) and str(sid) in retired:
            canon = retired[str(sid)]
            cid = int(canon) if isinstance(sid, int) else canon
            r = dict(r, signal_id=cid, alias_of_signal_id=cid)   # an alias row of its canonical, as in the seed
        out.append(r)
    return rename_capture(out, renames=load_renames())


# ---------------------------------------------------------------------------
# Scanner
# ---------------------------------------------------------------------------

def scan_tracked_files(
    repo_root: str | Path,
    old_paths: list[str],
    allow_prefixes: tuple[str, ...] = (),
) -> list[tuple[str, int, str]]:
    """Scan git-tracked files for old VSS path occurrences.

    Uses ``git ls-files -z`` to enumerate only tracked files.  Files whose
    suffix is not in ``SCAN_SUFFIXES`` are skipped.  Files whose repo-relative
    path starts with any entry in *allow_prefixes* are also skipped (use this
    to exclude known pre-rename fixture directories).

    Files that cannot be decoded as UTF-8 are skipped with a WARNING log
    message naming the file path; they do **not** appear in the return value.

    Returns a list of ``(repo_relative_path, lineno, old_path)`` tuples,
    one per match per line (1-based line numbers).  If the same old path
    appears multiple times on a single line, each occurrence produces its own
    tuple.
    """
    repo_root = Path(repo_root).resolve()
    result = subprocess.run(
        ["git", "-C", str(repo_root), "ls-files", "-z"],
        capture_output=True,
        check=True,
    )
    tracked = [entry for entry in result.stdout.split(b"\x00") if entry]

    matches: list[tuple[str, int, str]] = []
    needle = "Vehicle." if old_paths and all(p.startswith("Vehicle.") for p in old_paths) else ""

    for rel_bytes in tracked:
        rel = rel_bytes.decode("utf-8", errors="replace")
        if not any(rel.endswith(s) for s in SCAN_SUFFIXES):
            continue
        if allow_prefixes and any(rel.startswith(pfx) for pfx in allow_prefixes):
            continue

        abs_path = repo_root / rel
        try:
            text = abs_path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError) as exc:
            log.warning("vss_paths: skipping undecodable file %s: %s", rel, exc)
            continue

        # When every old path starts with ``Vehicle.`` (load_renames checks it for the shipped table), a file or
        # line without it can't match; skipping those keeps a whole-repo scan to seconds.
        if needle and needle not in text:
            continue
        for lineno, line in enumerate(text.splitlines(), start=1):
            if needle and needle not in line:
                continue
            for _, old_path in find_old_paths(line, old_paths):
                matches.append((rel, lineno, old_path))

    return matches
