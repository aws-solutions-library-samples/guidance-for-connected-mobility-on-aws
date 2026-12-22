"""Structural guard: every campaign-table write site must set ``owner``.

This test walks the repository's non-test, non-backup Python sources and finds
every ``put_item`` / ``update_item`` call that targets the campaigns table.
A write "targets the campaigns table" if EITHER:

  Signal A — the handle name itself contains the word ``campaign``
             (e.g. ``campaigns_table``, ``_campaigns_tbl_write``, ``campaigns``).

  Signal B — the handle is bound to a ``Table(...)`` call in the same file
             whose argument or assignment block contains "campaign".
             Catches short aliases like ``camp_table`` and ``table`` when
             re-bound to a campaigns ``Table()`` in the same scope.

Each detected write must either:

  (a) have ``'owner'`` or ``"owner"`` appearing within the preceding
      ``_OWNER_CONTEXT_LINES`` lines (the Item dict, UpdateExpression, or
      ExpressionAttributeNames / ExpressionAttributeValues block), or
  (b) be a recognised safe ``update_item`` call: an ``update_item`` carrying
      ``ConditionExpression`` with ``attribute_exists(campaignId)`` cannot
      create a new row, so it has no ``owner`` obligation.  This is a real
      property of the call, not an allowlist exception, or
  (c) appear in ``_ALLOWLIST`` with a written reason.

An ``_ALLOWLIST`` entry without a ``reason`` string is a test failure —
an allowlist without reasons becomes a silent bypass, which is the exact
failure mode this guard exists to prevent.

Context-window sizing: the farthest known good site is
``data_processing_api.py:1234`` where ``'owner'`` appears 17 lines before
the ``put_item`` call (inside the item dict built at L1207–1218).  We use 25
lines as a safety margin.  The window is bounded above at the previous
function/method definition (``def `` or ``async def `` at **any** indentation)
so an ``owner`` assignment in a prior function or method cannot bleed into the
check for the current one.

FIX GROUP 4, TASK 4.4 — load-bearing guard added 2026-09-15.
FIX GROUP 5, TASK 5.1 — boundary fixed for indented methods 2026-09-15.
"""
import hashlib
import importlib
import pathlib
import re
import sys
from typing import Iterator
from unittest.mock import MagicMock

import pytest

# ---------------------------------------------------------------------------
# Repository root — resolved relative to this file's location so the guard
# works regardless of cwd.
# ---------------------------------------------------------------------------
_REPO_ROOT = pathlib.Path(__file__).parent.parent.parent.parent

# ---------------------------------------------------------------------------
# Allowlist: sites explicitly exempt from the "must set owner" check.
#
# Each entry MUST carry a non-empty ``reason`` string.
# An allowlist without reasons is a silent bypass — the failure mode this
# guard exists to prevent.  The test will fail at collection time if any
# entry lacks a reason.
# ---------------------------------------------------------------------------
_ALLOWLIST: dict[str, str] = {
    # ── Entire directories ──────────────────────────────────────────────────
    # modules/campaign_manager is not wired into the CDK application and is
    # therefore never a live write path.  Established in spec.md § "Already built".
    "modules/campaign_manager": (
        "Not wired into the CDK application — never runs in deployed infra."
    ),
    # deployment/scripts/backups are frozen copies of earlier script versions.
    # They are not executed; scanning them would produce phantom findings.
    "deployment/scripts/backups": (
        "Frozen backup copies — not executed in any deploy or CI path."
    ),
    # ── Individual files ────────────────────────────────────────────────────
    # The backfill script's update_item IS the remediation that adds ``owner``
    # to rows written before this spec.  Flagging it inverts the guard's purpose.
    "deployment/scripts/backfill_campaign_owner.py": (
        "This script's update_item is the owner-backfill itself — it adds"
        " 'owner' to rows that predate this spec.  Flagging it would invert"
        " the purpose of the guard."
    ),
    # The stage 2 T8.1 run script is a frozen earlier implementation (run once against staging 2026-12-17),
    # superseded by deployment/scripts/attach_critical_campaigns.py, which is checked above (this older version
    # doesn't refuse a template without owner). Other .kiro/ run scripts stay in scope: they write live tables too.
    ".kiro/specs/2026-12-10-critical-events-stage-2/run/attach_critical_campaigns.py": (
        "Frozen T8.1 run script, superseded by deployment/scripts/attach_critical_campaigns.py (scanned);"
        " not run by any deploy, Makefile or CI target."
    ),
}

# Frozen files: exempt only while the file's bytes hash to the pinned sha256, and only by exact path (not prefix),
# so an edit to a "frozen" file drops its exemption and test_frozen_allowlist_entries_match_their_sha256 fails
# (security review p424s3 c1 S3). Re-pinning needs a reviewed reason, not just a new hash.
_FROZEN_SHA256: dict[str, str] = {
    ".kiro/specs/2026-12-10-critical-events-stage-2/run/attach_critical_campaigns.py":
        "d00bac4df3ebb362196ddd5a02ad2ef47fd324b6c54fb2ad20e72beda38ecb8a",
}


# ---------------------------------------------------------------------------
# Helper-built write sites: exempt by (path, enclosing function), never by file.
#
# The item written at these sites is built by a helper in another function,
# which sets ``owner``; the textual window stops at the enclosing ``def`` so it
# cannot see it.  Keyed narrowly so every other campaign write in the same file
# is still checked (a whole-file _ALLOWLIST entry would stop that, because
# _is_allowlisted is prefix-based).  Each entry is paired with a test below that
# calls the helper and asserts ``owner == "oem"`` on every item it builds, so the
# exemption cannot hide the helper losing its owner line.
# ---------------------------------------------------------------------------
# Value: (helper name, reason). Only a ``put_item(Item=<var>)`` whose ``<var>`` is bound in the same function
# to ``<helper>(...)``, directly or as the loop variable over a name bound to it, is exempt; any other write in
# the function is still checked, and the function must hold exactly one campaign write (review preexisting
# p274 c1 Critical).
_HELPER_BUILT_WRITES: dict[tuple[str, str], tuple[str, str]] = {
    ("deployment/scripts/live_vehicle_campaign.py", "run"): ("_campaign_item", (
        "put_item writes the item from _campaign_item(), which sets owner;"
        " pinned by test_live_vehicle_campaign_item_sets_owner."
    )),
    ("deployment/scripts/seed_decoder_and_campaign.py", "seed_obd_default_campaign_templates"): (
        "obd_default_campaign_items", (
            "put_item writes items from obd_default_campaign_items(), which sets owner;"
            " pinned by test_obd_default_campaign_items_set_owner."
        )),
}

_DEF_RE = re.compile(r"^(\s*)(?:async\s+)?def\s+(\w+)\s*\(")


def _enclosing_def(lines: list[str], call_lineno: int) -> tuple[str, int] | None:
    """(name, 1-based line) of the innermost ``def`` enclosing the 1-based ``call_lineno``, or None."""
    call_indent = len(lines[call_lineno - 1]) - len(lines[call_lineno - 1].lstrip())
    for idx in range(call_lineno - 2, -1, -1):
        m = _DEF_RE.match(lines[idx])
        if m and len(m.group(1)) < call_indent:
            return m.group(2), idx + 1
    return None


def _enclosing_function(lines: list[str], call_lineno: int) -> str | None:
    d = _enclosing_def(lines, call_lineno)
    return d[0] if d else None


def _function_body(lines: list[str], def_lineno: int) -> list[str]:
    """Lines of the function whose ``def`` is at 1-based ``def_lineno`` (until a non-blank line at <= its indent)."""
    indent = len(lines[def_lineno - 1]) - len(lines[def_lineno - 1].lstrip())
    body = []
    for ln in lines[def_lineno:]:
        if ln.strip() and len(ln) - len(ln.lstrip()) <= indent and not ln.lstrip().startswith((")", "#")):
            break
        body.append(ln)
    return body


def _bindings(body: list[str], name: str) -> list[str]:
    """Every line in body that binds ``name``: plain/augmented/annotated assignment, ``for name in``, walrus."""
    pat = re.compile(rf"^\s*{name}\s*(?::[^=]*)?(?:[-+*/|&%^@]|//|\*\*|<<|>>)?=(?!=)"
                     rf"|^\s*for\s+{name}\s+in\b|\b{name}\s*:=")
    return [ln for ln in body if pat.search(ln)]


def _is_helper_built_write(rel_path: str, lines: list[str], lineno: int, op: str) -> bool:
    """True only for ``put_item(Item=<var>)`` whose ``<var>`` is bound exactly once in the whole function, by
    ``<var> = <helper>(``, or by ``for <var> in <name>:`` with ``<name>`` bound exactly once, by
    ``<name> = <helper>(`` (review preexisting p274 c1 Critical, c2 Warning: no rebinding after the helper)."""
    if op != "put_item":
        return False
    d = _enclosing_def(lines, lineno)
    if not d or (rel_path, d[0]) not in _HELPER_BUILT_WRITES:
        return False
    helper = _HELPER_BUILT_WRITES[(rel_path, d[0])][0]
    m = re.search(r"\.put_item\(\s*Item\s*=\s*(\w+)\s*\)", lines[lineno - 1])
    if not m:
        return False
    var = m.group(1)
    body = _function_body(lines, d[1])
    from_helper = lambda ln, name: re.match(rf"^\s*{name}\s*=\s*{re.escape(helper)}\(", ln) is not None
    b = _bindings(body, var)
    if len(b) != 1:
        return False
    if from_helper(b[0], var):
        return True
    f = re.match(rf"^\s*for\s+{var}\s+in\s+(\w+)\s*:", b[0])
    if not f:
        return False
    nb = _bindings(body, f.group(1))
    return len(nb) == 1 and from_helper(nb[0], f.group(1))


# ---------------------------------------------------------------------------
# Delegated-owner write sites: exempt by (path, enclosing function, op) AND the call's exact text, never by file.
#
# The written value is built elsewhere in the script (a per-car row from attach_item(), UpdateItem kwargs from
# _update_kwargs() over MANAGED_KEYS, a rollback restore from the run record's MANAGED_KEYS before-image), so
# 'owner' never appears in the call's own window. Each entry must match exactly one write of that op in that
# function, whose first line is exactly the pinned text; any other write in the file is still checked. Each is
# pinned by a test below that runs the script's own write path and asserts owner on what it sends.
# ---------------------------------------------------------------------------
_ATTACH = "deployment/scripts/attach_critical_campaigns.py"
_DELEGATED_OWNER_WRITES: dict[tuple[str, str, str], tuple[str, str]] = {
    (_ATTACH, "_write_all", "put_item"): (
        "campaigns_tbl.put_item(Item={**item, 'createdAt': stamp}, ConditionExpression=PUT_CONDITION)",
        "CREATE writes a plan_items() row: a template (check_template refuses one without owner, pinned by"
        " deployment/scripts/tests/test_attach_critical_campaigns.py::test_refuses_template_without_owner) or an"
        " attach_item() per-car row, which copies template['owner']; pinned by"
        " test_attach_critical_create_rows_set_owner.",
    ),
    (_ATTACH, "_write_all", "update_item"): (
        "campaigns_tbl.update_item(**_update_kwargs(item, stored, stamp))",
        "UPDATE SETs every MANAGED_KEYS field, 'owner' among them, from the planned row; _write_all refuses a"
        " row without owner before any write (test_write_all_refuses_a_row_without_owner_before_any_write); pinned"
        " by test_attach_critical_update_kwargs_set_owner.",
    ),
    (_ATTACH, "run_rollback", "update_item"): (
        "campaigns_tbl.update_item(Key=key, UpdateExpression=expr.strip(),",
        "Rollback restores the MANAGED_KEYS before-image _write_all recorded, 'owner' among them, on a row that"
        " must exist (RESTORE_CONDITION updatedAt = :u); check_record refuses a before-image whose owner is not"
        " 'oem' (test_rollback_refuses_a_before_image_whose_owner_is_not_oem); pinned by"
        " test_attach_critical_rollback_restores_owner.",
    ),
}

_WRITE_CALL_RE = re.compile(r"^\s*\w+\.(put_item|update_item|batch_write_item|transact_write_items)\(")


def _function_writes(lines: list[str], fn: str, op: str) -> list[int]:
    """1-based line numbers of every ``<handle>.<op>(`` call whose innermost enclosing function is ``fn``."""
    return [n for n, ln in enumerate(lines, 1)
            if (m := _WRITE_CALL_RE.match(ln)) and m.group(1) == op and _enclosing_function(lines, n) == fn]


def _is_delegated_owner_write(rel_path: str, lines: list[str], lineno: int, op: str) -> bool:
    d = _enclosing_def(lines, lineno)
    entry = _DELEGATED_OWNER_WRITES.get((rel_path, d[0], op)) if d else None
    if entry is None:
        return False
    return _function_writes(lines, d[0], op) == [lineno] and lines[lineno - 1].strip() == entry[0]


# ---------------------------------------------------------------------------
# Source-file filtering
# ---------------------------------------------------------------------------

def _reason_is_valid(reason: str) -> bool:
    return isinstance(reason, str) and bool(reason.strip())


def _sha256(rel_path: str) -> str | None:
    try:
        return hashlib.sha256((_REPO_ROOT / rel_path).read_bytes()).hexdigest()
    except OSError:
        return None


def _is_allowlisted(rel_path: str) -> bool:
    normalised = rel_path.replace("\\", "/")
    if normalised in _FROZEN_SHA256:
        return _sha256(normalised) == _FROZEN_SHA256[normalised]
    for prefix in _ALLOWLIST:
        if prefix in _FROZEN_SHA256:
            continue  # frozen entries match their exact path and hash only (above)
        if normalised.startswith(prefix.replace("\\", "/")):
            return True
    return False


def _is_excluded_source(path: pathlib.Path) -> bool:
    rel = str(path.relative_to(_REPO_ROOT)).replace("\\", "/")
    # Skip test files.
    if "/tests/" in rel or rel.startswith("tests/"):
        return True
    if "_test.py" in rel or rel.endswith("_test.py"):
        return True
    if "test_" in pathlib.Path(rel).name:
        return True
    # Skip generated CDK output and ECR build staging directories.
    # These contain copies of source files — the canonical sources are under
    # services/ and deployment/scripts/.
    if "/cdk.out" in rel:
        return True
    if "/.build/" in rel:
        return True
    if "deployment/ecr/" in rel:
        return True
    # Skip virtual environments.
    if "/.venv/" in rel or "/venv/" in rel or "/site-packages/" in rel:
        return True
    # Skip this guard file itself.
    if "test_campaign_write_sites_set_owner.py" in rel:
        return True
    return False


def _source_files() -> Iterator[pathlib.Path]:
    for path in _REPO_ROOT.rglob("*.py"):
        if not _is_excluded_source(path):
            rel = str(path.relative_to(_REPO_ROOT)).replace("\\", "/")
            if not _is_allowlisted(rel):
                yield path


# ---------------------------------------------------------------------------
# Phase 1 — Signal B: enumerate per-file handles bound to campaign Table().
#
# For each file, finds every assignment of the form:
#
#     <varname> = <expr>.Table(...)
#
# where the Table(...) call's argument block (possibly multi-line) mentions
# "campaign".  Returns {varname: [assign_lineno, ...]} for that file.
#
# This catches aliases like ``camp_table``, ``table`` (when re-bound to the
# campaigns table mid-function), and ``ct`` that don't contain "campaign" in
# their own name.
# ---------------------------------------------------------------------------

def _campaign_table_handles_by_binding(
    lines: list[str],
) -> dict[str, list[int]]:
    """Return {varname: [lineno, ...]} for Table() bindings to campaigns tables."""
    handles: dict[str, list[int]] = {}
    i = 0
    while i < len(lines):
        stripped = lines[i].strip()
        # Must be an assignment AND contain a .Table( call.
        if ".Table(" not in stripped:
            i += 1
            continue
        m = re.match(r"^(\w+)\s*=", stripped)
        if not m:
            i += 1
            continue
        varname = m.group(1)
        # Collect the full assignment block (balance parentheses).
        depth = stripped.count("(") - stripped.count(")")
        j = i + 1
        while depth > 0 and j < len(lines):
            depth += lines[j].count("(") - lines[j].count(")")
            j += 1
        block_text = "\n".join(lines[i:j]).lower()
        if "campaign" in block_text:
            handles.setdefault(varname, []).append(i + 1)  # 1-based
        i += 1
    return handles


# ---------------------------------------------------------------------------
# Core write-site detection
# ---------------------------------------------------------------------------

_WRITE_OPS = ("put_item", "update_item")

# Lines to look back from the write call when checking for 'owner'.
# Must be >= 17 (farthest known-good distance in data_processing_api.py:1234).
_OWNER_CONTEXT_LINES = 25

_OWNER_RE = re.compile(r"""['"]owner['"]""")


def _effective_lookback_start(lines: list[str], call_lineno: int) -> int:
    """Return the start index (0-based) for the owner-context window.

    We stop at the most recent function or method definition (``def `` or
    ``async def `` at **any** indentation) so that an ``owner`` assignment in
    a sibling or preceding function/method cannot satisfy the check for the
    current function's write call.

    Using ``lstrip()`` rather than a column-0-only ``startswith`` ensures
    that class methods (indented ``def``) stop the walk just as top-level
    functions do.  The original column-0-only check would silently bleed
    backwards across method boundaries, allowing an ``owner`` token in a
    sibling method to satisfy the check for an entirely different method.
    """
    raw_start = max(0, call_lineno - 1 - _OWNER_CONTEXT_LINES)
    # Walk backwards from the line before the call to find a function boundary.
    for idx in range(call_lineno - 2, raw_start - 1, -1):
        stripped = lines[idx].lstrip()
        if stripped.startswith("def ") or stripped.startswith("async def "):
            return idx + 1  # Include the def line's *body*, not the def itself.
    return raw_start


def _strip_line_comment(line: str) -> str:
    """Return the code portion of a Python line with the comment stripped.

    Finds the first ``#`` character that is not inside a single- or
    double-quoted string literal and returns everything before it.
    This prevents comment text from satisfying the ``owner`` check — a
    comment containing ``'owner'`` must never count as code that sets the
    field.

    Only single-line string literals (no triple-quote spanning) are handled,
    which is sufficient for the guard's lookback window where multi-line
    string literals do not appear.
    """
    in_single = False  # inside '...'
    in_double = False  # inside "..."
    prev = ""
    for i, ch in enumerate(line):
        if ch == "'" and not in_double and prev != "\\":
            in_single = not in_single
        elif ch == '"' and not in_single and prev != "\\":
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            return line[:i]
        prev = ch
    return line


def _call_sets_owner(lines: list[str], call_lineno: int) -> bool:
    """Return True if 'owner' appears in the *code* of the context window.

    Comment text is stripped from each line before the search so that a
    comment containing ``'owner'`` cannot satisfy the check.  Only real code
    counts — a comment is never a substitute for the field being set.
    """
    start = _effective_lookback_start(lines, call_lineno)
    code_lines = [_strip_line_comment(l) for l in lines[start : call_lineno]]
    snippet = "\n".join(code_lines)  # up to but not including the call
    return bool(_OWNER_RE.search(snippet))


# Recognise an update_item that cannot create a row.
# An update_item carrying ConditionExpression with attribute_exists(campaignId)
# will raise ConditionalCheckFailedException rather than upsert when the item
# is absent, so it can never produce a row without a pre-existing owner field.
# This is a real property of the call, not an allowlist exception.
_CONDITION_EXISTS_RE = re.compile(
    r"ConditionExpression\s*=.*attribute_exists\s*\(\s*campaignId\s*\)",
    re.DOTALL,
)


def _is_upsert_safe(lines: list[str], call_lineno: int) -> bool:
    """Return True if an update_item call cannot upsert (create a new row).

    An update_item is upsert-safe if its call block contains a
    ``ConditionExpression`` that uses ``attribute_exists(campaignId)``.
    Such a call will raise ConditionalCheckFailedException rather than create
    a new item when the key is absent, so there is no way to produce an
    ownerless row.

    This recognition is a property of the call, not an allowlist exception.
    Burying it in the allowlist would hide the reasoning.
    """
    # Collect the call's argument block by balancing parentheses.
    # call_lineno is 1-based; the opening paren may be on that line or not.
    start_idx = call_lineno - 1  # 0-based index of the line with .update_item(
    depth = lines[start_idx].count("(") - lines[start_idx].count(")")
    end_idx = start_idx + 1
    while depth > 0 and end_idx < len(lines):
        depth += lines[end_idx].count("(") - lines[end_idx].count(")")
        end_idx += 1
    block = "\n".join(lines[start_idx:end_idx])
    return bool(_CONDITION_EXISTS_RE.search(block))


def _find_gaps_in_file(
    path: pathlib.Path,
) -> list[tuple[str, int, str]]:
    """Return (rel_path, lineno, op) for every uncovered campaign write in path."""
    try:
        src = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []

    lines = src.splitlines()
    rel_path = str(path.relative_to(_REPO_ROOT)).replace("\\", "/")

    # Signal B: handles bound via Table() to a campaigns table in this file.
    bound_handles = _campaign_table_handles_by_binding(lines)

    gaps: list[tuple[str, int, str]] = []

    for lineno, line in enumerate(lines, 1):
        stripped = line.strip()
        for op in _WRITE_OPS:
            if f".{op}(" not in stripped:
                continue
            call_match = re.match(r"^(\w+)\." + re.escape(op) + r"\(", stripped)
            if not call_match:
                continue
            handle = call_match.group(1)

            # Determine whether this handle targets the campaigns table.
            # Signal A: handle name contains "campaign" (case-insensitive).
            handle_is_campaign = "campaign" in handle.lower()

            # Signal B: handle was bound to a campaigns Table() earlier in file.
            bound_as_campaign = False
            if handle in bound_handles:
                # Only consider bindings that precede this call.
                prior_bindings = [ln for ln in bound_handles[handle] if ln <= lineno]
                bound_as_campaign = bool(prior_bindings)

            if not (handle_is_campaign or bound_as_campaign):
                continue  # Not a campaign-table write — skip.

            # An update_item with ConditionExpression=attribute_exists(campaignId)
            # cannot create a new row — ConditionalCheckFailedException fires when
            # the item is absent.  There is no owner obligation for such a call.
            # This is a recognised safe pattern, not an allowlist exception.
            if op == "update_item" and _is_upsert_safe(lines, lineno):
                continue

            if not _call_sets_owner(lines, lineno):
                if _is_helper_built_write(rel_path, lines, lineno, op):
                    continue  # item built by a helper that sets owner; pinned by a test below
                if _is_delegated_owner_write(rel_path, lines, lineno, op):
                    continue  # owner set by the script's own write path; pinned by a test below
                gaps.append((rel_path, lineno, op))

    return gaps


# ---------------------------------------------------------------------------
# Public: collect all gaps across the repo
# ---------------------------------------------------------------------------

def _collect_gaps() -> list[tuple[str, int, str]]:
    all_gaps: list[tuple[str, int, str]] = []
    for path in _source_files():
        all_gaps.extend(_find_gaps_in_file(path))
    return sorted(all_gaps)


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

def test_all_campaign_writes_set_owner() -> None:
    """Every campaign-table write must set owner or be explicitly allowlisted.

    EXPECTED FAILURE AT HEAD (before FG4.1–4.3 are applied).
    The following 6 sites were named in the Fix Group 4 reviewer enumeration:

      modules/cms_ui/source/handlers/main_api/index.py:2666  [put_item]
          create-vehicle-inline path — ``_campaign_item`` dict has no ``owner``

      modules/cms_ui/source/handlers/main_api/index.py:9194  [update_item]
          /fleet-campaigns/status fleet-level update — only sets ``status``

      modules/cms_ui/source/handlers/main_api/index.py:9210  [update_item]
          /fleet-campaigns/status child-vehicle update — only sets ``status``

      deployment/scripts/deploy_vehicle_campaign.py:186  [put_item]
          operator deployment script — ``item`` dict has no ``owner``

      deployment/scripts/seed_decoder_and_campaign.py:416  [put_item]
          seed_campaigns_table() — seeded row has no ``owner``

      deployment/scripts/seed_decoder_and_campaign.py:623  [put_item]
          seed_extra_templates() — template rows have no ``owner``

    The mechanical enumeration also discovers 3 additional gaps not in the
    reviewer's list (the spec's own enumeration was incomplete — that's the
    problem this guard was written to prevent):

      deployment/scripts/seed_uds_dtc_template.py:87  [put_item]
          standalone UDS-DTC template seeder — item dict has no ``owner``

      services/simulation/simulation_api.py:605  [put_item]
          Flask simulation API _assign_campaigns — item dict has no ``owner``

      services/simulation/simulation_api.py:628  [update_item]
          Flask simulation API _unassign_campaigns — update has no ``owner``

    All 9 sites will appear in the failure message at HEAD.
    Once FG4.1–4.3 fix the 6 primary sites, the remaining 3 must be either
    fixed or allowlisted (with a written reason) before the guard can pass.

    MUST PASS AT HEAD (already fixed before this guard was written):

      services/data_processing/lambda/data_processing_api.py:1106   put_item
      services/data_processing/lambda/data_processing_api.py:1146   update_item
      services/data_processing/lambda/data_processing_api.py:1234   put_item
      services/simulation/lambda/simulation_lambda.py:1118           put_item
      services/simulation/lambda/simulation_lambda.py:1177           put_item
      modules/cms_ui/source/handlers/main_api/index.py:9119          put_item
      modules/cms_ui/source/handlers/main_api/index.py:9148          put_item
    """
    # Validate allowlist before doing anything else.
    for key, reason in {**_ALLOWLIST, **{f"{p}::{f}": r for (p, f), (_h, r) in _HELPER_BUILT_WRITES.items()},
                        **{f"{p}::{f}::{o}": r for (p, f, o), (_t, r) in _DELEGATED_OWNER_WRITES.items()}}.items():
        assert _reason_is_valid(reason), (
            f"_ALLOWLIST entry {key!r} has an empty or missing reason string."
            " An allowlist without reasons is a silent bypass."
        )

    gaps = _collect_gaps()
    if not gaps:
        return  # All sites set owner — test passes.

    msg_lines = [
        "",
        "Campaign-table write sites that do NOT set 'owner':",
        "(each must either set owner or be added to _ALLOWLIST with a reason)",
        "",
    ]
    for rel_path, lineno, op in gaps:
        msg_lines.append(f"  {rel_path}:{lineno}  [{op}]")
    msg_lines.append("")
    pytest.fail("\n".join(msg_lines))


def test_guard_does_not_flag_non_campaign_tables() -> None:
    """The handle-binding must be precise: decoder-manifest and signal-catalog
    writes in ``seed_decoder_and_campaign.py`` must NOT be flagged.

    The ``table`` variable in that file is first bound to ``DECODER_TABLE``
    (L307) then re-bound to the campaigns table (L414, L534).  Writes made
    while ``table`` is bound to the decoder table (L312, L325, L361) must be
    invisible to the guard.
    """
    gaps = _collect_gaps()
    gap_keys = {(rp, ln) for rp, ln, _ in gaps}

    seed_file = "deployment/scripts/seed_decoder_and_campaign.py"
    # These three writes use ``table`` bound to DECODER_TABLE, not campaigns.
    for decoder_write_lineno in [312, 325, 361]:
        assert (seed_file, decoder_write_lineno) not in gap_keys, (
            f"Non-campaign write at {seed_file}:{decoder_write_lineno} was"
            " incorrectly flagged.  The guard's handle-binding is too broad."
        )


def test_allowlist_entries_have_reasons() -> None:
    """Every allowlist entry must carry a non-empty reason string."""
    for key, reason in _ALLOWLIST.items():
        assert _reason_is_valid(reason), (
            f"_ALLOWLIST[{key!r}] has an empty reason string."
            " Add a reason explaining why this site is exempt from the check."
        )



# ---------------------------------------------------------------------------
# FG5.1 — structural tests for the boundary fix and safe-pattern recognition
# ---------------------------------------------------------------------------

def test_boundary_stops_at_indented_method() -> None:
    """_effective_lookback_start must stop at a method def, not just a top-level def.

    Before FG5.1 the check was ``startswith("def ")``, column-0 only.  An
    indented ``def`` (i.e. a class method) would be skipped, allowing the
    lookback to read back into a sibling method's body.

    This test builds the exact bleed shape that occurs in simulation_api.py:
    a sibling method (_assign_campaigns) sets 'owner', then a second method
    (_unassign_campaigns) has a put_item with no 'owner'.  With the broken
    boundary the put_item passes because the owner from the sibling bleeds in.
    With the fixed boundary it is correctly flagged.

    This IS Mutation A's inverse — the test fails when the boundary fix is
    reverted to column-0-only ``startswith``.
    """
    # Craft a minimal file with two indented methods: first sets 'owner',
    # second has a put_item with no 'owner'.  The methods are close enough
    # that the broken 25-line window would see the 'owner' from the first.
    src = "\n".join([
        "class Manager:",
        "    def _assign(self, t):",
        "        item = {",
        "            'owner': 'platform',",
        "            'campaignId': 'x',",
        "        }",
        "        t.put_item(Item=item)",
        "",
        "    def _unassign(self, campaigns):",
        "        campaigns.put_item(Item={'campaignId': 'y'})",
    ])
    lines = src.splitlines()

    # The put_item in _unassign is at line 10 (1-based).
    call_lineno = 10

    start = _effective_lookback_start(lines, call_lineno)
    # The fixed boundary should stop at line 9 ("    def _unassign(...)"),
    # which is idx 8 (0-based); the function returns idx+1 = 9.
    # So the window starts at line 10 (idx 9), which is the _unassign body.
    # That body has no 'owner', so _call_sets_owner must return False.
    owner_found = _call_sets_owner(lines, call_lineno)
    assert not owner_found, (
        "_call_sets_owner returned True for a put_item in _unassign whose "
        "sibling method _assign has 'owner'.  The indented-method boundary "
        "is not stopping the lookback — the FG5.1 fix is not active."
    )

    # Also verify that the overall helper sees this as a gap.
    import tempfile, os
    with tempfile.NamedTemporaryFile(
        mode="w", suffix="_campaigns_test_boundary.py",
        dir=_REPO_ROOT, delete=False, encoding="utf-8"
    ) as f:
        f.write(src)
        tmp_path = pathlib.Path(f.name)
    try:
        gaps = _find_gaps_in_file(tmp_path)
        gap_linenos = {ln for _, ln, _ in gaps}
        assert call_lineno in gap_linenos, (
            f"_find_gaps_in_file did not flag the indented put_item at line "
            f"{call_lineno}.  Indented-method boundary is broken."
        )
    finally:
        tmp_path.unlink(missing_ok=True)


def test_upsert_safe_update_item_is_not_flagged() -> None:
    """An update_item with ConditionExpression=attribute_exists(campaignId) is safe.

    Such a call raises ConditionalCheckFailedException rather than upsert when
    the item is absent, so it cannot produce an ownerless row.  The guard must
    recognise this as a safe pattern — not flag it and not require an allowlist
    entry.

    This IS Mutation B's inverse — the test fails when ConditionExpression is
    stripped from the call (making it a true upsert that can create rows).
    """
    # Minimal file: _unassign uses update_item with ConditionExpression.
    safe_src = "\n".join([
        "class Manager:",
        "    def _unassign(self, campaigns):",
        "        campaigns.update_item(",
        "            Key={'campaignId': 'x'},",
        "            UpdateExpression='SET #s = :s',",
        "            ConditionExpression='attribute_exists(campaignId)',",
        "        )",
    ])
    safe_lines = safe_src.splitlines()
    call_lineno = 3  # the update_item line

    # _is_upsert_safe must return True
    assert _is_upsert_safe(safe_lines, call_lineno), (
        "_is_upsert_safe returned False for an update_item that has "
        "ConditionExpression=attribute_exists(campaignId).  The safe-pattern "
        "recognition is broken."
    )

    # Without ConditionExpression the same call is NOT safe.
    unsafe_src = "\n".join([
        "class Manager:",
        "    def _unassign(self, campaigns):",
        "        campaigns.update_item(",
        "            Key={'campaignId': 'x'},",
        "            UpdateExpression='SET #s = :s',",
        "        )",
    ])
    unsafe_lines = unsafe_src.splitlines()
    assert not _is_upsert_safe(unsafe_lines, call_lineno), (
        "_is_upsert_safe returned True for an update_item with NO "
        "ConditionExpression.  That call can upsert ownerless rows."
    )

    # The safe call must not appear in gaps reported by _find_gaps_in_file.
    import tempfile
    with tempfile.NamedTemporaryFile(
        mode="w", suffix="_campaigns_safe_pattern.py",
        dir=_REPO_ROOT, delete=False, encoding="utf-8"
    ) as f:
        f.write(safe_src)
        tmp_path = pathlib.Path(f.name)
    try:
        gaps = _find_gaps_in_file(tmp_path)
        gap_linenos = {ln for _, ln, _ in gaps}
        assert call_lineno not in gap_linenos, (
            f"_find_gaps_in_file flagged the upsert-safe update_item at line "
            f"{call_lineno} as a gap.  The safe-pattern check is not applied."
        )
    finally:
        tmp_path.unlink(missing_ok=True)

    # The UNSAFE call (no ConditionExpression) MUST appear in gaps.
    with tempfile.NamedTemporaryFile(
        mode="w", suffix="_campaigns_unsafe_pattern.py",
        dir=_REPO_ROOT, delete=False, encoding="utf-8"
    ) as f:
        f.write(unsafe_src)
        tmp_path = pathlib.Path(f.name)
    try:
        gaps = _find_gaps_in_file(tmp_path)
        gap_linenos = {ln for _, ln, _ in gaps}
        assert call_lineno in gap_linenos, (
            f"_find_gaps_in_file did NOT flag the unsafe update_item at line "
            f"{call_lineno}.  An ownerless upsert must always be flagged."
        )
    finally:
        tmp_path.unlink(missing_ok=True)



# ---------------------------------------------------------------------------
# FG6.1 — comment-stripping tests
# ---------------------------------------------------------------------------

def test_comment_owner_token_does_not_satisfy_check() -> None:
    """A comment containing ``'owner'`` must NOT satisfy _call_sets_owner.

    This is the bypass FG6.1 closes.  Before the fix, a call block preceded
    only by a comment mentioning ``'owner'`` passed the check — the guard was
    reading comment text as if it were code.  After the fix, only code counts.

    Mutation A inverse: strip ConditionExpression from the status update_item
    and leave the comment — _call_sets_owner must return False (no owner in code).
    The full guard must then FLAG the call.
    """
    # update_item with ConditionExpression removed, comment still mentions owner.
    src = "\n".join([
        "def _update(campaigns, campaign_id, new_status):",
        "    # 'owner' is not set — ConditionExpression prevents upsert",
        "    campaigns.update_item(",
        "        Key={'campaignId': campaign_id},",
        "        UpdateExpression='SET #s = :s',",
        "    )",
    ])
    lines = src.splitlines()
    call_lineno = 3  # the update_item line (1-based)

    # Comment-only 'owner' must NOT satisfy the owner check.
    assert not _call_sets_owner(lines, call_lineno), (
        "_call_sets_owner returned True when 'owner' appears only in a comment."
        " Comment text must not satisfy the ownership check."
    )

    # The full guard must flag this site via _find_gaps_in_file.
    import tempfile
    with tempfile.NamedTemporaryFile(
        mode="w", suffix="_campaigns_comment_bypass.py",
        dir=_REPO_ROOT, delete=False, encoding="utf-8"
    ) as f:
        f.write(src)
        tmp_path = pathlib.Path(f.name)
    try:
        gaps = _find_gaps_in_file(tmp_path)
        gap_linenos = {ln for _, ln, _ in gaps}
        assert call_lineno in gap_linenos, (
            f"_find_gaps_in_file did NOT flag the update_item at line "
            f"{call_lineno} even though 'owner' appears only in a comment."
            " The comment-bypass is still open."
        )
    finally:
        tmp_path.unlink(missing_ok=True)


def test_owner_string_literal_still_counts() -> None:
    """A genuine ``'owner'`` dict key in code must still satisfy _call_sets_owner.

    Stripping comments must not strip string literals.  The ``'owner'`` key
    appearing in the item-dict built *before* the put_item call is real code
    and must still be detected.  (The lookback window covers lines BEFORE the
    call line, not the call's own argument block.)
    """
    # put_item where 'owner' is built into item dict above the call.
    src = "\n".join([
        "def _create(campaigns, campaign_id):",
        "    item = {",
        "        'owner': 'oem',",
        "        'campaignId': campaign_id,",
        "    }",
        "    campaigns.put_item(Item=item)",
    ])
    lines = src.splitlines()
    # put_item is at line 6 (1-based); 'owner' is at line 3 — before the call.
    call_lineno = 6

    assert _call_sets_owner(lines, call_lineno), (
        "_call_sets_owner returned False when 'owner' is a genuine dict key."
        " Code-level 'owner' tokens must still satisfy the check."
    )


def test_strip_line_comment_preserves_string_with_hash() -> None:
    """_strip_line_comment must not truncate a string that contains a ``#``."""
    # A string literal containing # is not a comment.
    line = "    x = {'key': '#not-a-comment', 'owner': 'oem'}"
    stripped = _strip_line_comment(line)
    # The whole line should survive intact because the # is inside a string.
    assert "'owner'" in stripped, (
        "_strip_line_comment wrongly stripped a # that was inside a string "
        f"literal.  Input: {line!r}  Output: {stripped!r}"
    )
    assert "#not-a-comment" in stripped, (
        "_strip_line_comment removed content from inside a string literal."
        f"  Input: {line!r}  Output: {stripped!r}"
    )


def test_strip_line_comment_removes_trailing_comment() -> None:
    """_strip_line_comment must strip a trailing # comment from a code line."""
    line = "    x = something  # 'owner' mentioned here should be stripped"
    stripped = _strip_line_comment(line)
    assert "'owner'" not in stripped, (
        "_strip_line_comment did not remove 'owner' from the comment portion."
        f"  Input: {line!r}  Output: {stripped!r}"
    )
    assert "something" in stripped, (
        "_strip_line_comment removed the code portion of the line."
        f"  Input: {line!r}  Output: {stripped!r}"
    )


# ---------------------------------------------------------------------------
# Helper-built writes: the helpers behind _HELPER_BUILT_WRITES set owner.
# ---------------------------------------------------------------------------

_SCRIPTS_DIR = _REPO_ROOT / "deployment" / "scripts"


def _import_script(name: str, stub_boto3: bool = False):
    """Import a deployment script by name; stub boto3 for scripts that call STS at import."""
    for p in (str(_SCRIPTS_DIR), str(_SCRIPTS_DIR / "_lib")):
        if p not in sys.path:
            sys.path.insert(0, p)
    with pytest.MonkeyPatch.context() as mp:
        if stub_boto3:
            fake = MagicMock()
            fake.Session.return_value.client.return_value.get_caller_identity.return_value = {
                "Account": "123456789012"}
            mp.setitem(sys.modules, "boto3", fake)
        sys.modules.pop(name, None)
        mod = importlib.import_module(name)
        sys.modules.pop(name, None)
    return mod


def test_helper_built_write_entries_name_real_write_sites() -> None:
    """Each _HELPER_BUILT_WRITES entry still names a function containing a campaign write.

    A stale entry would silently exempt whatever write later lands in that function."""
    for (rel, fn), (helper, reason) in _HELPER_BUILT_WRITES.items():
        assert _reason_is_valid(reason), f"{rel}::{fn} has no reason"
        lines = (_REPO_ROOT / rel).read_text(encoding="utf-8").splitlines()
        writes = [n for n, ln in enumerate(lines, 1)
                  if re.match(r"^\s*\w+\.(put_item|update_item|batch_write_item|transact_write_items)\(", ln)
                  and _enclosing_function(lines, n) == fn]
        assert len(writes) == 1, f"{rel}::{fn} must hold exactly one write, found {writes}"
        assert _is_helper_built_write(rel, lines, writes[0], "put_item"), (
            f"{rel}::{fn}'s write is not put_item(Item=<var>) with <var> from {helper}()")


def test_live_vehicle_campaign_item_sets_owner() -> None:
    """live_vehicle_campaign.run() writes _campaign_item(); that item carries owner == 'oem'."""
    lvc = _import_script("live_vehicle_campaign")
    item = lvc._campaign_item(vin="VIN0000000000TEST", vehicle_id="veh-1", fleet_id="fleet-1",
                              stage="staging", signal_ids=[1, 2, 3])
    assert item.get("owner") == "oem"


def test_obd_default_campaign_items_set_owner() -> None:
    """seed_obd_default_campaign_templates() writes obd_default_campaign_items(); each carries owner == 'oem'."""
    sdc = _import_script("seed_decoder_and_campaign", stub_boto3=True)
    from obd_block import default_campaigns, load_block  # noqa: PLC0415  (_lib, on sys.path via _import_script)

    block = load_block()
    catalog_ids = {int(i) for _n, ids, _p in default_campaigns(block) for i in ids}
    items = sdc.obd_default_campaign_items(block, catalog_ids)
    assert items, "obd_default_campaign_items() built no items"
    assert [it.get("owner") for it in items] == ["oem"] * len(items)


# ---------------------------------------------------------------------------
# Delegated-owner writes: attach_critical_campaigns.py's three writes carry owner.
#
# Each test runs the script's own write path against a MagicMock table and asserts owner on what it sends.
# Mutations caught (applied and observed failing, prompt p424s3): 'owner' deleted from attach_item() fails
# test_attach_critical_create_rows_set_owner; 'owner' deleted from MANAGED_KEYS fails
# test_attach_critical_update_kwargs_set_owner and test_attach_critical_rollback_restores_owner.
# ---------------------------------------------------------------------------

_ACC_STAMP = "2026-12-21T00:00:00+00:00"
_ACC_REF = "meridian-azimuth-v1"
_ACC_VIN = "MRDNAZ00000000001"


def _acc_template() -> dict:
    name = "cms-critical-crash_stopped"
    return {"campaignId": f"{name}#{_ACC_REF}", "campaignName": name, "status": "ACTIVE", "targetArn": "template",
            "description": "Car trigger for critical_event.crash_stopped", "owner": "oem",
            "collectionScheme": {"conditionBasedCollectionScheme": {"expression": "$variable.`1401` > 1.0",
                                                                    "minimumIntervalMs": 1000}},
            "signalsToCollect": [1401], "restrictToDecoderManifest": _ACC_REF}


def _set_values(kwargs: dict) -> dict:
    """{attribute name: value} for every ``#k = :v`` in an UpdateItem's SET clause."""
    expr = kwargs["UpdateExpression"].split(" REMOVE ")[0]
    assert expr.startswith("SET "), expr
    out = {}
    for part in expr[len("SET "):].split(", "):
        name, value = (s.strip() for s in part.split("="))
        out[kwargs["ExpressionAttributeNames"][name]] = kwargs["ExpressionAttributeValues"][value]
    return out


def test_frozen_allowlist_entries_match_their_sha256() -> None:
    """Each frozen file is still byte-for-byte the pinned one, is allowlisted with a reason, and only by exact path.

    A frozen file that is absent is skipped: the public mirror drops .kiro/ (.publish-exclude) but ships this test,
    and an absent file is never scanned, so its exemption has nothing to cover. A present file must match its hash."""
    present = {rel: digest for rel, digest in _FROZEN_SHA256.items() if (_REPO_ROOT / rel).is_file()}
    if not present:
        pytest.skip("no frozen file is present in this tree (mirror-shaped checkout)")
    for rel, digest in present.items():
        assert rel in _ALLOWLIST and _reason_is_valid(_ALLOWLIST[rel]), f"{rel} has no _ALLOWLIST reason"
        assert _sha256(rel) == digest, f"{rel} changed since it was frozen: its exemption no longer applies"
        assert _is_allowlisted(rel)
        assert not _is_allowlisted(rel + ".bak"), "a frozen entry must not match by prefix"
        assert not _is_allowlisted(rel[: -len(".py")] + "_v2.py")


def test_frozen_entry_is_dropped_when_the_hash_differs(monkeypatch) -> None:
    rel = next(iter(_FROZEN_SHA256))
    monkeypatch.setitem(_FROZEN_SHA256, rel, "0" * 64)
    assert not _is_allowlisted(rel)


def test_kiro_run_scripts_are_scanned() -> None:
    """.kiro/ run and live-check scripts write live tables, so only named frozen files may be skipped."""
    assert not _is_excluded_source(_REPO_ROOT / ".kiro/specs/x/run/w.py")
    assert not _is_allowlisted(".kiro/specs/x/run/w.py")


def test_delegated_owner_write_entries_name_real_write_sites() -> None:
    """Each _DELEGATED_OWNER_WRITES entry names exactly one write of its op in its function, with the pinned text.

    A stale entry would otherwise exempt whatever write later lands in that function."""
    for (rel, fn, op), (text, reason) in _DELEGATED_OWNER_WRITES.items():
        assert _reason_is_valid(reason), f"{rel}::{fn}::{op} has no reason"
        lines = (_REPO_ROOT / rel).read_text(encoding="utf-8").splitlines()
        writes = _function_writes(lines, fn, op)
        assert len(writes) == 1, f"{rel}::{fn} must hold exactly one {op}, found {writes}"
        assert lines[writes[0] - 1].strip() == text, f"{rel}:{writes[0]} is not the pinned call {text!r}"
        assert _is_delegated_owner_write(rel, lines, writes[0], op)
        # Narrow: the same text under another op, or another function, is not exempt.
        assert not _is_delegated_owner_write(rel, lines, writes[0], "batch_write_item")
        other_fn = next(f for (r, f, _o) in _DELEGATED_OWNER_WRITES if r == rel and f != fn)
        moved = list(lines)
        moved.insert(writes[0] - 1, f"def {other_fn}():")
        assert not _is_delegated_owner_write(rel, moved, writes[0] + 1, op), "pinned text in another function"


def test_attach_critical_create_rows_set_owner(tmp_path) -> None:
    """_write_all's CREATE put_item: the template row and the attach_item() per-car row both carry owner == 'oem'."""
    acc = _import_script("attach_critical_campaigns")
    items = acc.plan_items([_acc_template()], [(_ACC_VIN, _ACC_REF)])
    assert any(i["targetArn"] == f"vehicle:{_ACC_VIN}" for i in items), "no per-car row planned"
    tbl = MagicMock()
    record = {"table": "cms-test-campaigns", "stamp": _ACC_STAMP, "entries": []}
    acc._write_all(tbl, [("CREATE", i, None) for i in items], record, str(tmp_path / "r.json"), _ACC_STAMP,
                   lambda *_: None)
    written = [c.kwargs["Item"] for c in tbl.put_item.call_args_list]
    assert len(written) == len(items)
    assert [w.get("owner") for w in written] == ["oem"] * len(items)


def test_attach_critical_update_kwargs_set_owner(tmp_path) -> None:
    """_write_all's UPDATE update_item SETs owner == 'oem' from the planned per-car row."""
    acc = _import_script("attach_critical_campaigns")
    item = acc.attach_item(_acc_template(), _ACC_VIN)
    stored = {**item, "owner": "platform", "createdAt": _ACC_STAMP}
    tbl = MagicMock()
    record = {"table": "cms-test-campaigns", "stamp": _ACC_STAMP, "entries": []}
    acc._write_all(tbl, [("UPDATE", item, stored)], record, str(tmp_path / "r.json"), _ACC_STAMP, lambda *_: None)
    (call,) = tbl.update_item.call_args_list
    assert _set_values(call.kwargs).get("owner") == "oem"


def test_attach_critical_rollback_restores_owner(tmp_path) -> None:
    """run_rollback's restore update_item SETs back the owner the UPDATE's before-image recorded.

    The before-image's owner must be 'oem' (check_record refuses any other, p424s3 c1 S1), so the stored row
    differs from the planned one in its description and the restore must still SET owner."""
    acc = _import_script("attach_critical_campaigns")
    item = acc.attach_item(_acc_template(), _ACC_VIN)
    stored = {**item, "description": "an older rule", "createdAt": _ACC_STAMP}
    path = str(tmp_path / "r.json")
    record = {"table": "cms-test-campaigns", "stamp": _ACC_STAMP, "entries": []}
    acc._write_all(MagicMock(), [("UPDATE", item, stored)], record, path, _ACC_STAMP, lambda *_: None)
    tbl = MagicMock()
    tbl.get_item.return_value = {"Item": {**item, "updatedAt": _ACC_STAMP}}
    assert acc.run_rollback({"campaigns": tbl}, record_path=path, table_name="cms-test-campaigns", apply=True,
                            print_fn=lambda *_: None) == 0
    (call,) = tbl.update_item.call_args_list
    restored = _set_values(call.kwargs)
    assert restored.get("owner") == "oem" and restored.get("description") == "an older rule"
