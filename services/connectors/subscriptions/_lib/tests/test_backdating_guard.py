# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""D2 back-dating guard: no Lambda handler passes `granted_at=` or `effective_at=`.

Spec `2026-11-09-cs-data-products` D2: a grant or consent created *after* a
record's collection time does not cover that record.  The ``granted_at`` and
``effective_at`` parameters on ``grants.grant()`` and ``consent.record_consent()``
are intentional back-dating overrides.  Only the migration script and the seed
scripts may supply them (they predate the grant infrastructure).  No Lambda
handler should ever back-date — doing so would cause records collected before the
back-dated timestamp to be served under a grant the owner had not yet given.

This file is a cross-handler static analysis, deliberately executable rather
than documentary — per `~/.kiro/steering/agentic-tiers.md`: "a boundary that
exists only in a prompt is a boundary that will be crossed."

Reviewed and added per Cycle 2 Suggestion (review.md 2026-11-10):
  "Add a guard test in the style of test_consumer_id_is_immutable_service_wide.py
   that no Lambda handler passes them."

Cycle 3 fix (review.md Warning 4): detector now resolves import aliases so that
  ``from _lib.grants import grant as _lib_grant; _lib_grant(..., granted_at=...)``
is caught, and so are names assigned from it (``g = _lib_grant``) and ``**`` splats
into these functions (review c4 Suggestion). Other indirections (``getattr``, passing
the function as an argument) are not detected.  Mutant BG1 verified: adding
``granted_at=now.replace(year=now.year - 1)`` to an ``_lib_grant(...)`` call in
``admin_grants/handler.py`` causes ``test_no_handler_passes_backdating_kwargs``
to fail, confirming the guard is enforcing the property, not just its presence.
"""
from __future__ import annotations

import ast
import os

_SERVICE_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))

#: Keyword argument names whose appearance in a grant/consent call signals
#: back-dating — allowed only in migration/seed scripts, never in handlers.
_BACKDATING_KWARGS = frozenset({"granted_at", "effective_at"})

#: Library function names that accept back-dating kwargs.
#: These are the *canonical* names before alias resolution.
_BACKDATING_FUNCTIONS = frozenset({"grant", "record_consent"})


def _handler_sources() -> list[str]:
    """Every handler.py under the service, excluding tests and caches."""
    out = []
    for root, dirs, files in os.walk(_SERVICE_ROOT):
        dirs[:] = [
            d for d in dirs
            if d not in {"tests", "__pycache__", ".pytest_cache", ".build"}
        ]
        for f in files:
            if f == "handler.py":
                out.append(os.path.join(root, f))
    assert out, "found no handler.py sources — the walk root is wrong"
    return out


def _build_alias_map(tree: ast.AST) -> dict[str, str]:
    """Build {local_alias → canonical_func_name} from ImportFrom statements.

    Covers every aliased import form used by Lambda handlers under this service:

      from _lib.grants import grant as X           →  {X: "grant"}
      from grants import grant as X                →  {X: "grant"}  (Lambda fallback)
      from _lib.consent import record_consent as X →  {X: "record_consent"}
      from consent import record_consent as X      →  {X: "record_consent"} (Lambda fallback)

    Plain unaliased imports (``from _lib.grants import grant``) leave the name
    unchanged so they already match ``_BACKDATING_FUNCTIONS`` directly.

    Module-level aliases (``import _lib.grants as g; g.grant(...)``) produce an
    ``ast.Attribute`` node whose ``.attr`` is ``"grant"`` — still matched by the
    existing attribute-access path without alias resolution.
    """
    alias_map: dict[str, str] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.ImportFrom):
            continue
        for alias in node.names:
            orig = alias.name       # e.g. "grant"
            as_name = alias.asname  # e.g. "_lib_grant", or None when no alias
            if orig in _BACKDATING_FUNCTIONS and as_name is not None:
                alias_map[as_name] = orig
    return alias_map


def _find_backdating_calls(source: str) -> list[tuple[int, str, str]]:
    """Return (lineno, func_name, kwarg_name) for calls that pass a backdating kwarg.

    Flags calls to ``grant`` or ``record_consent`` — or any name that resolves to
    those functions via import-alias analysis — that also carry a ``granted_at=``
    or ``effective_at=`` keyword argument.

    Import alias forms detected:
      • ``from _lib.grants import grant as X; X(..., granted_at=...)``
      • ``from grants import grant as X; X(..., granted_at=...)``
      • ``from _lib.consent import record_consent as X; X(..., effective_at=...)``
      • ``from consent import record_consent as X; X(..., effective_at=...)``

    Attribute-call forms are caught by the existing ``.attr`` check:
      • ``_grants.grant(..., granted_at=...)``
      • ``g.grant(..., granted_at=...)``  (after ``import _lib.grants as g``)

    Dataclass constructors such as ``GrantRow(granted_at=…)`` are NOT flagged
    because their function name does not match the allow-listed set.
    """
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []

    alias_map = _build_alias_map(tree)  # {local_name → canonical}
    # Names assigned from a backdating function (``g = _lib_grant``), to a fixed
    # point so chains resolve too (review c4 Suggestion, BG2).
    changed = True
    while changed:
        changed = False
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and isinstance(node.value, (ast.Name, ast.Attribute)):
                src = node.value.id if isinstance(node.value, ast.Name) else node.value.attr
                canon = alias_map.get(src, src)
                if canon not in _BACKDATING_FUNCTIONS:
                    continue
                for t in node.targets:
                    if isinstance(t, ast.Name) and alias_map.get(t.id) != canon:
                        alias_map[t.id] = canon
                        changed = True

    findings: list[tuple[int, str, str]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        # Resolve the called function name.
        func_name: str = ""
        if isinstance(node.func, ast.Name):
            func_name = node.func.id
        elif isinstance(node.func, ast.Attribute):
            func_name = node.func.attr
        # Resolve through alias map (e.g. _lib_grant → grant)
        canonical = alias_map.get(func_name, func_name)
        if canonical not in _BACKDATING_FUNCTIONS:
            continue
        # Check for backdating keyword arguments; a ``**mapping`` splat can carry
        # one unseen, so it is flagged too (review c4 Suggestion, BG3).
        for kw in node.keywords:
            if kw.arg in _BACKDATING_KWARGS:
                findings.append((node.lineno, func_name, kw.arg))
            elif kw.arg is None:
                findings.append((node.lineno, func_name, "**splat"))
    return findings


def test_no_handler_passes_backdating_kwargs():
    """No Lambda handler may call grant() or record_consent() with granted_at= or effective_at=.

    These parameters back-date the grant/consent timestamp, causing records
    collected before that timestamp to be served retroactively.  Only migration
    and seed scripts, which run once during deployment, are permitted to do this.

    Mutation guard BG1 verified: adding ``granted_at=now.replace(year=now.year - 1)``
    to an ``_lib_grant(...)`` call in ``admin_grants/handler.py`` caused this test
    to fail, confirming the alias-aware detector catches the aliased import form.
    """
    offenders: list[tuple[str, int, str, str]] = []
    for path in _handler_sources():
        source = open(path, encoding="utf-8").read()
        for lineno, func_name, kwarg_name in _find_backdating_calls(source):
            offenders.append((os.path.relpath(path, _SERVICE_ROOT), lineno, func_name, kwarg_name))

    assert not offenders, (
        "A Lambda handler passes a backdating parameter to grant() or record_consent(), "
        "which would cause pre-existing records to be served under a retroactive grant "
        "or consent.  Only migration/seed scripts may use these parameters.\n"
        + "\n".join(
            f"  {p}:{ln}  {fn}(..., {kw}=…)"
            for p, ln, fn, kw in offenders
        )
    )


# ---------------------------------------------------------------------------
# Self-tests: alias forms  (Cycle 3, Warning 4 fix)
# ---------------------------------------------------------------------------

def test_detector_flags_aliased_lib_grant():
    """``from _lib.grants import grant as _lib_grant; _lib_grant(..., granted_at=...)`` is flagged.

    This is the exact import pattern in admin_grants/handler.py.  Before the
    Cycle 3 fix the detector matched only by literal function name, so this form
    silently escaped the guard.
    """
    source = (
        "from _lib.grants import grant as _lib_grant\n"
        "result = _lib_grant(client=c, table_name=t, product_id='p',\n"
        "                    granted_at=now.replace(year=now.year - 1))\n"
    )
    findings = _find_backdating_calls(source)
    assert findings, (
        "detector found nothing for 'from _lib.grants import grant as _lib_grant; "
        "_lib_grant(..., granted_at=...)' — alias resolution is broken"
    )
    assert any(kw == "granted_at" for _, _, kw in findings), (
        "detector parsed the aliased call but missed the granted_at keyword"
    )


def test_detector_flags_lambda_fallback_grant_alias():
    """``from grants import grant as X; X(..., granted_at=...)`` is flagged.

    This is the form used in the ``except ModuleNotFoundError`` fallback path
    inside Lambda handlers.
    """
    source = (
        "from grants import grant as _grant_fn\n"
        "_grant_fn(client=c, table_name=t, granted_at=ts)\n"
    )
    findings = _find_backdating_calls(source)
    assert findings, (
        "detector found nothing for Lambda-fallback 'from grants import grant as "
        "_grant_fn; _grant_fn(..., granted_at=...)'"
    )
    assert any(kw == "granted_at" for _, _, kw in findings)


def test_detector_flags_lambda_fallback_consent_alias():
    """``from consent import record_consent as Y; Y(..., effective_at=...)`` is flagged."""
    source = (
        "from consent import record_consent as _rc\n"
        "_rc(client=c, subject_key=sk, effective_at=ts)\n"
    )
    findings = _find_backdating_calls(source)
    assert findings, (
        "detector found nothing for Lambda-fallback 'from consent import "
        "record_consent as _rc; _rc(..., effective_at=...)'"
    )
    assert any(kw == "effective_at" for _, _, kw in findings)


def test_detector_does_not_flag_clean_aliased_call():
    """An aliased call WITHOUT backdating kwargs must NOT be flagged.

    ``from _lib.grants import grant as _lib_grant; _lib_grant(...)`` with no
    ``granted_at=`` or ``effective_at=`` argument should pass cleanly.
    """
    source = (
        "from _lib.grants import grant as _lib_grant\n"
        "result = _lib_grant(client=c, table_name=t, product_id='p',\n"
        "                    actor='admin', now=now, dry_run=True)\n"
    )
    findings = _find_backdating_calls(source)
    assert not findings, (
        "detector incorrectly flagged an aliased call that carries no backdating "
        "kwargs — only granted_at= and effective_at= should trigger the guard"
    )


# ---------------------------------------------------------------------------
# Existing self-tests (unchanged)
# ---------------------------------------------------------------------------

def test_detector_flags_planted_backdating_grant():
    """Self-test: the detector MUST flag a deliberately planted example.

    Without this, a regex or AST bug that silently matches nothing would let the
    guard above pass forever while enforcing nothing.
    """
    # Plant a call that should be flagged.
    bad_grant = "_grants.grant(client=c, table_name=t, granted_at=ts)"
    findings = _find_backdating_calls(bad_grant)
    assert findings, (
        "the backdating detector found nothing in a deliberately planted "
        "_grants.grant(…, granted_at=…) call — the detector is broken"
    )
    assert any(kw == "granted_at" for _, _, kw in findings), (
        "detector parsed the call but missed the granted_at keyword"
    )

    bad_consent = "record_consent(client=c, effective_at=ts)"
    findings2 = _find_backdating_calls(bad_consent)
    assert findings2, (
        "the backdating detector found nothing in a deliberately planted "
        "record_consent(…, effective_at=…) call — the detector is broken"
    )
    assert any(kw == "effective_at" for _, _, kw in findings2), (
        "detector parsed the call but missed the effective_at keyword"
    )


def test_detector_does_not_flag_dataclass_constructors():
    """GrantRow(granted_at=…) must NOT be flagged — it is an in-memory object.

    The admin_grants handler constructs GrantRow objects in its GET path to
    compute the effect of a hypothetical grant/revoke.  These are not calls to
    grants.grant() and must not trigger the guard.
    """
    dataclass_usage = (
        "row = GrantRow(\n"
        "    target='vin#X', product_id='p', state='granted',\n"
        "    granted_at=now, revoked_at=None,\n"
        ")\n"
    )
    findings = _find_backdating_calls(dataclass_usage)
    assert not findings, (
        "the detector incorrectly flagged GrantRow(granted_at=…) — only "
        "grant() and record_consent() calls should be checked"
    )


def test_detector_does_not_flag_read_access():
    """row.granted_at (attribute read) must not be flagged."""
    read_only = "ts = row.granted_at\nif row.granted_at < now:\n    pass\n"
    findings = _find_backdating_calls(read_only)
    assert not findings, (
        "the detector flagged attribute read access — it must only flag keyword "
        "arguments in function call positions"
    )


def test_detector_flags_assignment_alias_and_splat():
    """review c4 Suggestion: BG2 (assignment alias) and BG3 (``**`` splat)."""
    bg2 = (
        "from _lib.grants import grant as _lib_grant\n"
        "g = _lib_grant\n"
        "h2 = g\n"
        "h2(client=c, granted_at=ts)\n"
    )
    assert any(kw == "granted_at" for _, _, kw in _find_backdating_calls(bg2))
    bg3 = (
        "from _lib.consent import record_consent\n"
        "record_consent(client=c, **{'effective_at': ts})\n"
    )
    assert any(kw == "**splat" for _, _, kw in _find_backdating_calls(bg3))
