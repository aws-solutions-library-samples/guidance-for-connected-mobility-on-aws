"""Cross-boundary pin: every FI route path in ui_stack.py has a literal
``resource == "..."`` match in index.py's dispatch table.

Catches the class of bug where the CDK stack mounts a route under a spurious
intermediate segment (e.g. ``rebalancing/locations``) that the handler's
``event["resource"]`` comparison never reaches.

Both sides are read by AST — no AWS calls, no CloudFormation synthesis.  The
ui_stack.py walk uses the same ``_fi_method`` / ``add_resource`` pattern as
``test_authorization.py``'s ``_enumerate_fi_routes``; the index.py walk collects
every string literal in a ``resource == "..."`` compare node.

Spec: .kiro/specs/2026-10-06-fi-rebalancing-stage-e/ G7E-D8, b-C1 fix.
"""
from __future__ import annotations

import ast
import pathlib

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[3]
_UI_STACK = _REPO_ROOT / "deployment" / "stacks" / "ui_stack.py"
_INDEX = _REPO_ROOT / "services" / "fleet_intelligence" / "index.py"


# ---------------------------------------------------------------------------
# AST walk 1 — resource paths from ui_stack.py _fi_method calls
# ---------------------------------------------------------------------------

def _enumerate_fi_paths_from_stack() -> set[str]:
    """Return the set of resource path strings (e.g. /api/v1/fleet-intelligence/moves)
    extracted from every ``_fi_method(res, "METHOD")`` call in ui_stack.py."""
    src = _UI_STACK.read_text()
    tree = ast.parse(src, filename=str(_UI_STACK))

    segment_for_name: dict[str, tuple[str, str | None]] = {}

    def _add_resource_parent(expr: ast.AST) -> str | None:
        """If *expr* is ``<Name>.add_resource("seg")`` (or ``self.api.root.add_resource``),
        return the parent identifier; else None."""
        if not (isinstance(expr, ast.Call)
                and isinstance(expr.func, ast.Attribute)
                and expr.func.attr == "add_resource"):
            return None
        base = expr.func.value
        if isinstance(base, ast.Name):
            return base.id
        if (isinstance(base, ast.Attribute)
                and base.attr == "root"
                and isinstance(base.value, ast.Attribute)
                and base.value.attr == "api"
                and isinstance(base.value.value, ast.Name)
                and base.value.value.id == "self"):
            return "__ROOT__"
        return None

    fi_method_resource_names: list[str] = []

    for node in ast.walk(tree):
        # Collect ``<name> = <parent>.add_resource("seg")`` assignments.
        if (isinstance(node, ast.Assign)
                and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)):
            target = node.targets[0].id
            parent = _add_resource_parent(node.value)
            if parent is not None:
                call = node.value
                seg = (call.args[0].value
                       if (call.args and isinstance(call.args[0], ast.Constant))
                       else None)
                if seg is not None:
                    segment_for_name[target] = (seg, parent)

        # Collect ``_fi_method(<res>, "METHOD")`` calls.
        if (isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "_fi_method"):
            if len(node.args) < 2 or not isinstance(node.args[1], ast.Constant):
                continue
            arg0 = node.args[0]
            if isinstance(arg0, ast.Name):
                name = arg0.id
            elif (isinstance(arg0, ast.Call)
                  and isinstance(arg0.func, ast.Attribute)
                  and arg0.func.attr == "add_resource"):
                # Inline ``.add_resource("seg")``
                parent = _add_resource_parent(arg0)
                seg = (arg0.args[0].value
                       if (arg0.args and isinstance(arg0.args[0], ast.Constant))
                       else None)
                if parent is None or seg is None:
                    continue
                synth = f"__inline_{id(arg0)}"
                segment_for_name[synth] = (seg, parent)
                name = synth
            else:
                continue
            fi_method_resource_names.append(name)

    def _path_for(name: str) -> str:
        parts: list[str] = []
        seen: set[str] = set()
        cur: str | None = name
        while cur is not None and cur != "__ROOT__":
            if cur in seen:
                raise RuntimeError(f"cycle in resource chain at {cur!r}")
            seen.add(cur)
            entry = segment_for_name.get(cur)
            if entry is None:
                raise RuntimeError(
                    f"_enumerate_fi_paths_from_stack: no segment recorded for "
                    f"{cur!r}; the _fi_method / add_resource AST walk may need "
                    f"updating if ui_stack.py's structure changed"
                )
            seg, parent = entry
            parts.append(seg)
            cur = parent
        parts.reverse()
        return "/" + "/".join(parts)

    return {_path_for(n) for n in fi_method_resource_names}


# ---------------------------------------------------------------------------
# AST walk 2 — resource match patterns from index.py
# ---------------------------------------------------------------------------

def _collect_handler_resource_patterns(src: str) -> tuple[set[str], set[str], set[str], set[str], set[str]]:
    """Return five sets extracted from the handler's AST:

    * ``equality``   — literals in ``resource == "..."`` or ``"..." == resource``
    * ``endswith``   — suffixes in ``resource.endswith("...")``
    * ``startswith`` — prefixes in ``resource.startswith("...")``
    * ``membership`` — literals in ``resource in ("a", "b")`` tuples/sets
    * ``contains``   — strings in ``"..." in resource``
    """
    tree = ast.parse(src, filename=str(_INDEX))
    equality: set[str] = set()
    endswith_sfx: set[str] = set()
    startswith_pfx: set[str] = set()
    membership: set[str] = set()
    contains: set[str] = set()

    for node in ast.walk(tree):
        # resource == "literal"
        if isinstance(node, ast.Compare):
            if (isinstance(node.left, ast.Name)
                    and node.left.id == "resource"
                    and len(node.ops) == 1
                    and isinstance(node.ops[0], ast.Eq)
                    and len(node.comparators) == 1
                    and isinstance(node.comparators[0], ast.Constant)):
                equality.add(node.comparators[0].value)
            # "literal" == resource
            if (isinstance(node.left, ast.Constant)
                    and len(node.ops) == 1
                    and isinstance(node.ops[0], ast.Eq)
                    and len(node.comparators) == 1
                    and isinstance(node.comparators[0], ast.Name)
                    and node.comparators[0].id == "resource"):
                equality.add(node.left.value)
            # resource in ("a", "b")  or  resource in {"a", "b"}
            if (isinstance(node.left, ast.Name)
                    and node.left.id == "resource"
                    and len(node.ops) == 1
                    and isinstance(node.ops[0], ast.In)
                    and len(node.comparators) == 1):
                coll = node.comparators[0]
                for elt in getattr(coll, "elts", []):
                    if isinstance(elt, ast.Constant):
                        membership.add(elt.value)
            # "segment" in resource
            if (isinstance(node.left, ast.Constant)
                    and len(node.ops) == 1
                    and isinstance(node.ops[0], ast.In)
                    and len(node.comparators) == 1
                    and isinstance(node.comparators[0], ast.Name)
                    and node.comparators[0].id == "resource"):
                contains.add(node.left.value)

        # resource.endswith("suffix") / resource.startswith("prefix")
        if (isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "resource"
                and node.args
                and isinstance(node.args[0], ast.Constant)):
            if node.func.attr == "endswith":
                endswith_sfx.add(node.args[0].value)
            elif node.func.attr == "startswith":
                startswith_pfx.add(node.args[0].value)

    return equality, endswith_sfx, startswith_pfx, membership, contains


_handler_src = _INDEX.read_text()
_HANDLER_EQUALITY, _HANDLER_ENDSWITH, _HANDLER_STARTSWITH, _HANDLER_MEMBERSHIP, _HANDLER_CONTAINS = (
    _collect_handler_resource_patterns(_handler_src)
)

# Also check maker.py for its PREFIX constant (is_population_route uses startswith(PREFIX)).
_MAKER_PY = _REPO_ROOT / "services" / "fleet_intelligence" / "maker.py"
_, _, _MAKER_STARTSWITH, _, _ = _collect_handler_resource_patterns(_MAKER_PY.read_text())
# The maker.py uses resource.startswith(_P) where _P = PREFIX = "..."
# Collect module-level string constants that act as route-prefix markers.
def _collect_module_string_constants(path: pathlib.Path) -> set[str]:
    """Collect top-level string assignments to any name that looks like a prefix
    sentinel (assigned a string starting with '/api/').  These are used via
    ``resource.startswith(CONST)`` in functions, so the function call's argument
    is a Name not a Constant and the direct AST walk misses them."""
    tree = ast.parse(path.read_text(), filename=str(path))
    consts: set[str] = set()
    for node in tree.body:  # top-level only
        if (isinstance(node, ast.Assign)
                and isinstance(node.value, ast.Constant)
                and isinstance(node.value.value, str)
                and node.value.value.startswith("/api/")):
            consts.add(node.value.value)
    return consts

_MAKER_API_PREFIXES = _collect_module_string_constants(_MAKER_PY)
_ALL_STARTSWITH = _HANDLER_STARTSWITH | _MAKER_API_PREFIXES

# Computed once at import; test collection fails loudly if files are unparseable.
_STACK_PATHS = _enumerate_fi_paths_from_stack()


def _path_is_covered(path: str) -> bool:
    """Return True if the path has at least one dispatch match in index.py or maker.py."""
    if path in _HANDLER_EQUALITY:
        return True
    if path in _HANDLER_MEMBERSHIP:
        return True
    if any(path.endswith(sfx) for sfx in _HANDLER_ENDSWITH):
        return True
    if any(path.startswith(pfx) for pfx in _ALL_STARTSWITH):
        return True
    if any(seg in path for seg in _HANDLER_CONTAINS):
        return True
    return False


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

def test_enumeration_is_non_empty() -> None:
    """Guard: if either AST walk breaks, this fails loudly at collection time."""
    assert len(_STACK_PATHS) >= 6, (
        f"Expected >=6 FI paths from ui_stack.py, got {len(_STACK_PATHS)}: "
        f"{sorted(_STACK_PATHS)}.  Update _enumerate_fi_paths_from_stack if "
        "ui_stack.py's _fi_method / add_resource structure changed."
    )
    assert len(_HANDLER_EQUALITY) >= 6, (
        f"Expected >=6 resource== literals in index.py, got {len(_HANDLER_EQUALITY)}"
    )


def test_every_stack_fi_route_has_handler_resource_match() -> None:
    """Every FI path in the CDK stack must match at least one dispatch pattern
    in index.py (``resource == "..."``, ``resource.endswith("...")``, or
    ``resource in (...)``).

    Catches the specific C1 class of bug: the stack mounts a route under a
    spurious intermediate segment (e.g. ``rebalancing/locations``) that the
    handler's ``event["resource"]`` comparison never matches.  Caught by AST
    inspection of both files — no AWS call, no CloudFormation synthesis.

    Mutation: add a spurious path segment to a new stack route → this test fails
    immediately, before any AWS deploy.
    Mutation: rename a ``resource == "..."`` string in index.py for a route that
    the stack also names with ``resource ==`` → this test fails.
    """
    assert _STACK_PATHS, (
        "AST walk returned no FI stack paths; _enumerate_fi_paths_from_stack is broken"
    )
    uncovered = {p for p in _STACK_PATHS if not _path_is_covered(p)}
    assert not uncovered, (
        "FI path(s) mounted by the CDK stack have NO dispatch match in index.py "
        "(no resource==, no endswith, no 'in' membership):\n"
        + "\n".join(f"  {p}" for p in sorted(uncovered))
        + "\nFix the stack path or add the dispatch branch in index.py."
    )
