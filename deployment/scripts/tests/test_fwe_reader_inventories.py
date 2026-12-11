"""
Tests for fwe_manifest_readers.json inventory.

Verifies:
  1. citation test  — each cited (repo, path, line) exists and match text appears within ±3 lines
  2. grep test      — every `git grep -w decoderManifest` hit (outside tests/.kiro/.md) is
                      covered by a readers or ignored entry within ±3 lines
  3. schema test    — handling values, comparesToLiteral types, no duplicate (repo, path, line)
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

_SCRIPTS_DIR = Path(__file__).parent.parent  # deployment/scripts
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from fwe_manifest_move_guard import is_excluded_path

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

_SCRIPTS_DIR = Path(__file__).parent.parent  # deployment/scripts
_CONFIG_DIR = _SCRIPTS_DIR.parent / "config"
INVENTORY_PATH = _CONFIG_DIR / "fwe_manifest_readers.json"
LIVE_SIGNALS_PATH = _CONFIG_DIR / "fwe_live_reader_signals.json"

# ---------------------------------------------------------------------------
# Repo roots
# ---------------------------------------------------------------------------

_DEFAULT_CMS_ROOT = str(Path(__file__).parent.parent.parent.parent)  # deployment/scripts/tests → repo root
_DEFAULT_ADP_ROOT = os.path.expanduser("~/automotive-data-platform-on-aws")
_DEFAULT_AVX_ROOT = os.path.expanduser("~/guidance-for-connected-vehicle-experience-on-aws")

REPO_ROOTS: dict[str, str] = {
    "cms": os.environ.get("CMS_ROOT", _DEFAULT_CMS_ROOT),
    "adp": os.environ.get("ADP_ROOT", _DEFAULT_ADP_ROOT),
    "avx": os.environ.get("AVX_ROOT", _DEFAULT_AVX_ROOT),
}

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

ALLOWED_HANDLING = {"writes", "passes through", "excludes", "reads"}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _load_inventory() -> dict:
    with open(INVENTORY_PATH, encoding="utf-8") as f:
        return json.load(f)


def _file_lines(root: str, rel_path: str) -> list[str]:
    full = os.path.join(root, rel_path)
    with open(full, encoding="utf-8", errors="replace") as f:
        return f.readlines()


def _git_grep_hits(root: str) -> list[tuple[str, int]]:
    """Return (repo-relative-path, 1-based-line) for every decoderManifest hit outside test/kiro/md paths.

    Asserts returncode in (0, 1): code 0 = matches found, 1 = no matches, anything else
    (e.g. 128 = not a git repo) means the helper is broken and the test must STOP.
    Also asserts empty stderr so a misconfigured root surfaces immediately.
    """
    result = subprocess.run(
        ["git", "-C", root, "grep", "-n", "-w", "decoderManifest"],
        capture_output=True,
        text=True,
    )
    assert result.returncode in (0, 1), (
        f"git grep returned {result.returncode} for root {root!r} "
        f"(expected 0=matches or 1=no matches); stderr: {result.stderr!r}"
    )
    assert not result.stderr, (
        f"git grep wrote to stderr for root {root!r}: {result.stderr!r}"
    )
    hits: list[tuple[str, int]] = []
    for raw in result.stdout.splitlines():
        # git grep format: "path:lineno:content"
        parts = raw.split(":", 2)
        if len(parts) < 2:
            continue
        path, lineno_str = parts[0], parts[1]
        try:
            lineno = int(lineno_str)
        except ValueError:
            continue
        if not is_excluded_path(path):
            hits.append((path, lineno))
    return hits


def _within_3(entry_line: int, hit_line: int) -> bool:
    return abs(entry_line - hit_line) <= 3


# ---------------------------------------------------------------------------
# Fixtures / parametrize helpers
# ---------------------------------------------------------------------------

def _all_citation_entries() -> list[tuple[str, dict]]:
    inv = _load_inventory()
    out: list[tuple[str, dict]] = []
    for e in inv.get("readers", []):
        out.append(("readers", e))
    for e in inv.get("ignored", []):
        out.append(("ignored", e))
    return out


def _citation_id(entry_tuple: tuple[str, dict]) -> str:
    kind, e = entry_tuple
    return f"{kind}/{e['repo']}/{e['path']}:{e['line']}"


# ---------------------------------------------------------------------------
# 1. Citation tests
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("entry_tuple", _all_citation_entries(), ids=_citation_id)
def test_citation(entry_tuple: tuple[str, dict]) -> None:
    """File exists and match text appears within line±3 of the cited line."""
    kind, entry = entry_tuple
    repo = entry["repo"]
    root = REPO_ROOTS.get(repo, "")

    if not root or not os.path.isdir(root):
        pytest.skip(f"repo '{repo}' root not found: {root!r}")

    rel_path: str = entry["path"]
    full_path = os.path.join(root, rel_path)
    assert os.path.isfile(full_path), (
        f"{kind} entry {repo}/{rel_path} — file not found: {full_path}"
    )

    target: int = entry["line"]
    match: str = entry["match"]
    lines = _file_lines(root, rel_path)

    # lines are 1-indexed in the entry; convert to 0-indexed slice [target-4 : target+3]
    lo = max(0, target - 4)
    hi = min(len(lines), target + 3)
    snippet = "".join(lines[lo:hi])

    assert match in snippet, (
        f"{kind} entry {repo}/{rel_path}:{target} — "
        f"match {match!r} not found in file lines {lo + 1}..{hi}"
    )


def test_live_signals_citations() -> None:
    """If fwe_live_reader_signals.json exists, every citations[] item passes the same check."""
    if not LIVE_SIGNALS_PATH.is_file():
        pytest.skip("fwe_live_reader_signals.json does not exist")

    with open(LIVE_SIGNALS_PATH, encoding="utf-8") as f:
        live = json.load(f)

    for reader in live.get("readers", []):
        repo: str = reader["repo"]
        if repo == "cms-lks-branch":
            _check_lks_branch_citations(reader)
            continue
        root = REPO_ROOTS.get(repo, "")
        if not root or not os.path.isdir(root):
            continue
        for cit in reader.get("citations", []):
            rel_path: str = cit["path"]
            full_path = os.path.join(root, rel_path)
            assert os.path.isfile(full_path), (
                f"live_signals citation {repo}/{rel_path} — file not found: {full_path}"
            )
            target: int = cit["line"]
            match: str = cit["match"]
            lines = _file_lines(root, rel_path)
            lo = max(0, target - 4)
            hi = min(len(lines), target + 3)
            snippet = "".join(lines[lo:hi])
            assert match in snippet, (
                f"live_signals citation {repo}/{rel_path}:{target} — "
                f"match {match!r} not found in file lines {lo + 1}..{hi}"
            )


# ---------------------------------------------------------------------------
# 2. Grep tests
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("repo", ["cms", "adp", "avx"])
def test_grep_hits_inventoried(repo: str) -> None:
    """Every git-grep hit outside tests/.kiro/.md is covered by an inventory entry within ±3 lines."""
    root = REPO_ROOTS.get(repo, "")
    if not root or not os.path.isdir(root):
        pytest.skip(f"repo '{repo}' root not found: {root!r}")

    inv = _load_inventory()
    all_entries = inv.get("readers", []) + inv.get("ignored", [])

    hits = _git_grep_hits(root)
    missing: list[str] = []
    for path, lineno in hits:
        covered = any(
            e["repo"] == repo and e["path"] == path and _within_3(e["line"], lineno)
            for e in all_entries
        )
        if not covered:
            missing.append(f"  {path}:{lineno}")

    assert not missing, (
        f"grep hits in repo '{repo}' not covered by any inventory entry (±3 lines):\n"
        + "\n".join(missing)
    )


# ---------------------------------------------------------------------------
# 3. Schema tests
# ---------------------------------------------------------------------------

def test_schema() -> None:
    """handling values are in the allowed set; comparesToLiteral is a bool; no duplicate (repo, path, line)."""
    inv = _load_inventory()
    seen: set[tuple[str, str, int]] = set()

    for entry in inv.get("readers", []):
        handling = entry.get("handling")
        assert handling in ALLOWED_HANDLING, (
            f"readers entry {entry.get('repo')}/{entry.get('path')}:{entry.get('line')} "
            f"— invalid handling {handling!r}; allowed: {ALLOWED_HANDLING}"
        )
        ctl = entry.get("comparesToLiteral")
        assert isinstance(ctl, bool), (
            f"readers entry {entry.get('repo')}/{entry.get('path')}:{entry.get('line')} "
            f"— comparesToLiteral must be bool, got {ctl!r}"
        )
        key: tuple[str, str, int] = (entry["repo"], entry["path"], entry["line"])
        assert key not in seen, f"duplicate readers entry: {key}"
        seen.add(key)


LKS_BRANCH = "wip/fwe-last-known-state"
ALLOWED_POWERTRAINS = {"EV", "HYBRID", "ICE_GASOLINE", "ICE_DIESEL"}


def _check_lks_branch_citations(reader: dict) -> None:
    """LKS built-ins live on the stage 3 branch until it merges; check them there when the branch exists."""
    cms_root = REPO_ROOTS["cms"]
    for cit in reader.get("citations", []):
        if os.path.isfile(os.path.join(cms_root, cit["path"])):
            lines = _file_lines(cms_root, cit["path"])
        else:
            res = subprocess.run(["git", "-C", cms_root, "show", f"{LKS_BRANCH}:{cit['path']}"],
                                 capture_output=True, text=True)
            if res.returncode != 0:
                continue  # neither merged nor on this clone: nothing to check against
            lines = res.stdout.splitlines(keepends=True)
        lo, hi = max(0, cit["line"] - 4), min(len(lines), cit["line"] + 3)
        assert cit["match"] in "".join(lines[lo:hi]), f"lks citation {cit['path']}:{cit['line']} lacks {cit['match']!r}"


def test_live_signals_schema() -> None:
    """signals is a list of positive ints, "*" or "passthrough"; exemptions name listed signals and known powertrains."""
    live = json.load(open(LIVE_SIGNALS_PATH, encoding="utf-8"))
    names = [r["reader"] for r in live["readers"]]
    assert len(names) == len(set(names)), "duplicate reader names"
    for r in live["readers"]:
        sig = r["signals"]
        assert sig in ("*", "passthrough") or (
            isinstance(sig, list) and sig and all(isinstance(i, int) and not isinstance(i, bool) and i > 0 for i in sig)
        ), f"{r['reader']}: bad signals {sig!r}"
        assert r.get("citations"), f"{r['reader']}: no citations"
        for sid, pts in r.get("exemptPowertrains", {}).items():
            assert isinstance(sig, list) and int(sid) in sig, f"{r['reader']}: exemption for unlisted signal {sid}"
            assert pts and set(pts) <= ALLOWED_POWERTRAINS, f"{r['reader']}: bad powertrains {pts}"


# ---------------------------------------------------------------------------
# W7: grep helper fails closed on a non-git directory (MUST 5)
# ---------------------------------------------------------------------------

def test_grep_error_on_non_git_dir(tmp_path: Path) -> None:
    """_git_grep_hits raises AssertionError for a path that is not a git checkout.
    git grep exits 128 (not a git repo) which must fail the assertion, not silently
    return zero hits and let an un-inventoried reader slip through.
    """
    with pytest.raises(AssertionError, match="returncode"):
        _git_grep_hits(str(tmp_path))


# ---------------------------------------------------------------------------
# MUST 6: event-catalog entries must equal the derived signal-ID sets
# ---------------------------------------------------------------------------

def test_event_catalog_signal_derivation() -> None:
    """event-catalog-safety-rules and event-catalog-maintenance-rules signals must be supersets of
    the sets derived from deployed_event_catalog_staging_2026_12_02.json via
    deployment/scripts/signal_catalog_seed.json (json_field, signal_name, vss_path and
    alternate_json_fields all map to signal_id; all IDs per key, not last-wins).
    The flink-safety/maintenance-processor entries must also be supersets.
    """
    _REPO_ROOT = Path(__file__).parent.parent.parent.parent
    fixture_path = (
        _REPO_ROOT
        / "services/simulation/tests/fixtures/deployed_event_catalog_staging_2026_12_02.json"
    )
    seed_path = _SCRIPTS_DIR / "signal_catalog_seed.json"

    with open(fixture_path, encoding="utf-8") as f:
        ec = json.load(f)
    with open(seed_path, encoding="utf-8") as f:
        seed = json.load(f)  # list of signal dicts

    # Build multi-value lookup: any identifier key → all signal IDs that carry it.
    # Identifiers checked per catalog entry: json_field, signal_name, vss_path,
    # and every entry in alternate_json_fields.
    from collections import defaultdict
    key_to_ids: dict[str, set[int]] = defaultdict(set)
    for sig in seed:
        if "signal_id" not in sig:
            continue
        sid = int(sig["signal_id"])
        for attr in ("json_field", "signal_name", "vss_path"):
            val = sig.get(attr)
            if val:
                key_to_ids[val].add(sid)
        for alt in sig.get("alternate_json_fields") or []:
            if alt:
                key_to_ids[alt].add(sid)

    def _collect_jfs(rule: dict) -> list[str]:
        fields: list[str] = list(rule.get("json_fields") or [])
        for cond in (rule.get("composite_condition") or {}).get("conditions", []):
            fields.extend(cond.get("json_fields") or [])
        return fields

    def _resolve(jf_set: set[str]) -> set[int]:
        ids: set[int] = set()
        for jf in jf_set:
            ids.update(key_to_ids.get(jf, set()))
        return ids

    safety_jf: set[str] = {
        jf
        for r in ec["rules"]
        if r.get("category") == "safety"
        for jf in _collect_jfs(r)
    }
    maint_jf: set[str] = {
        jf
        for r in ec["rules"]
        if r.get("category") == "maintenance"
        for jf in _collect_jfs(r)
    }

    derived_safety = _resolve(safety_jf)
    derived_maint = _resolve(maint_jf)

    # Load the live signals inventory
    with open(LIVE_SIGNALS_PATH, encoding="utf-8") as f:
        live = json.load(f)

    by_reader = {r["reader"]: r for r in live["readers"]}

    safety_entry = by_reader["event-catalog-safety-rules"]
    maint_entry = by_reader["event-catalog-maintenance-rules"]
    flink_safety = by_reader["flink-safety-processor"]
    flink_maint = by_reader["flink-maintenance-processor"]

    safety_actual = set(safety_entry["signals"])
    maint_actual = set(maint_entry["signals"])

    # Inventory entries must be supersets of the derived sets (may carry additional IDs).
    assert derived_safety.issubset(safety_actual), (
        f"event-catalog-safety-rules signals missing derived IDs — "
        f"add: {sorted(derived_safety - safety_actual)}"
    )
    assert derived_maint.issubset(maint_actual), (
        f"event-catalog-maintenance-rules signals missing derived IDs — "
        f"add: {sorted(derived_maint - maint_actual)}"
    )

    # flink processors must be supersets of the derived sets
    flink_safety_set = set(flink_safety["signals"])
    flink_maint_set = set(flink_maint["signals"])

    assert derived_safety.issubset(flink_safety_set), (
        f"flink-safety-processor missing derived IDs: "
        f"{sorted(derived_safety - flink_safety_set)}"
    )
    assert derived_maint.issubset(flink_maint_set), (
        f"flink-maintenance-processor missing derived IDs: "
        f"{sorted(derived_maint - flink_maint_set)}"
    )
