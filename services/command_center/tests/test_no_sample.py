"""No provider serves sample data (spec 2026-12-11-command-center § D1 "source").

Two checks:

1. Runtime: every registered provider, run against fakes, labels every scope's figures with a
   real source kind, a non-empty ``source.ref`` when the kind is not ``none``, and
   ``status == "not_connected"`` exactly when the kind is ``none``.
2. Static (AST) over ``providers/*.py``. The rule, kept simple on purpose: a numeric literal
   other than ``0`` and ``1`` is a violation when it appears anywhere inside
   * a dict literal's value or a dict comprehension's value (``{"x": 41}``, ``_zero()``
     returning ``{"opened_24h": 41}``, ``v = {"silent_24h": 41}`` later passed as ``counts=v``);
   * a ``dict(...)`` keyword value (``dict(silent_24h=41)``);
   * any call's ``counts=`` keyword value;
   * an augmented assignment's value (``t["x"] += 1`` is an accumulator step; ``+= 41`` is not);
   * a value stored by subscript (``counts["x"] = 41``).
   ``0`` starts an accumulator and ``1`` is an increment. Windows, grace periods and page caps
   are module-level constants; a module-level ``NAME = <numeric literal expression>`` other than
   0/1 must use a name in ``CONSTANT_ALLOWLIST``, so a new literal constant is a reviewed choice.
"""
from __future__ import annotations

import ast
import glob
import os

import pytest

import contract
import registry
import test_providers as world
from providers import Clients

PROVIDERS_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "providers")


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("ATHENA_OUTPUT_LOC", world.LOC)
    return dict(world.ENV)


@pytest.mark.parametrize("tile_id", contract.TILE_IDS)
def test_every_scope_names_a_real_source(env, tile_id):
    clients = Clients(ddb=world.world_ddb(), s3=world.world_s3())
    out = registry.PROVIDERS[tile_id].read(env, clients, world.NOW)
    assert "all" in out
    for scope, f in out.items():
        src = f["source"]
        assert src["kind"] in {"ddb", "s3_cache", "none"}, (tile_id, scope)
        if src["kind"] == "none":
            assert f["status"] == "not_connected", (tile_id, scope)
        else:
            assert src["ref"], (tile_id, scope)
            assert f["status"] != "not_connected", (tile_id, scope)
        assert f["id"] == tile_id


def _is_num(node: ast.AST) -> bool:
    return (isinstance(node, ast.Constant) and isinstance(node.value, (int, float))
            and not isinstance(node.value, bool))


# Named module constants a provider may set to a literal (windows, grace, caps, row caps).
CONSTANT_ALLOWLIST = frozenset({
    "SILENT_AFTER_S", "ACTIVE_WITHIN_S", "PENDING_GRACE_S", "WINDOW_S",
    "MAX_PAGES", "VEHICLES_MAX_PAGES", "MAX_ROWS", "ROW_CAP",
    "MAX_CAMPAIGNS", "MAX_BATCH_ROUNDS",  # OTA read caps (T5.1): past them the read fails
})


def _bad_literals(node: ast.AST | None) -> list[ast.Constant]:
    """Numeric literals other than 0 and 1 anywhere in ``node``'s subtree."""
    if node is None:
        return []
    return [n for n in ast.walk(node) if _is_num(n) and n.value not in (0, 1)]


def _all_literal(node: ast.AST) -> bool:
    """An expression built only from numeric literals (``86400``, ``24 * 3600``)."""
    return all(isinstance(n, (ast.Constant, ast.BinOp, ast.UnaryOp, ast.operator, ast.unaryop))
               for n in ast.walk(node)) and any(_is_num(n) for n in ast.walk(node))


def violations(source: str, filename: str = "<src>") -> list[str]:
    tree = ast.parse(source, filename)
    out = []

    def flag(where: ast.AST | None, what: str) -> None:
        for lit in _bad_literals(where):
            out.append(f"{filename}:{lit.lineno} literal {lit.value!r} in {what}")

    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            for v in node.values:
                flag(v, "dict value")
        elif isinstance(node, ast.DictComp):
            flag(node.value, "dict comprehension value")
        elif isinstance(node, ast.Call):
            is_dict = isinstance(node.func, ast.Name) and node.func.id == "dict"
            for kw in node.keywords:
                if is_dict:
                    flag(kw.value, "dict(...) keyword")
                elif kw.arg == "counts":
                    flag(kw.value, "counts=")
        elif isinstance(node, ast.AugAssign):
            flag(node.value, "augmented assignment")
        elif isinstance(node, ast.Assign) and any(isinstance(t, ast.Subscript) for t in node.targets):
            flag(node.value, "subscript store")
    for node in tree.body:
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None and _all_literal(node.value):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            names = [t.id for t in targets if isinstance(t, ast.Name)]
            if _bad_literals(node.value) and not all(n in CONSTANT_ALLOWLIST for n in names):
                out.append(f"{filename}:{node.lineno} module constant {names} not in CONSTANT_ALLOWLIST")
    return out


def test_rule_catches_a_sample_literal():
    assert violations('f(counts={"silent_24h": 41})')
    assert violations('counts = {"a": 0, "b": 7}')
    assert violations('c_counts["a"] = 3')
    assert violations('f(counts=41)')
    assert not violations('f(counts={"a": 0})\ncounts = {k: 0 for k in ks}\ncounts["a"] += 1')


@pytest.mark.parametrize("src", [
    'def _zero():\n    return {"opened_24h": 41}',
    'f(counts=dict(silent_24h=41))',
    'v = {"silent_24h": 41}\nf(counts=v)',
    'counts = {k: 41 for k in ks}',
    't["x"] += 41',
    't["x"] += 40 + 1',
    'FAKE_TOTAL = 41',
])
def test_rule_catches_review_cycle_1_shapes(src):
    assert violations(src), src


def test_rule_allows_named_constants_and_accumulators():
    src = ("SILENT_AFTER_S = 86400\nWINDOW_S = 24 * 3600\nMAX_PAGES = 10\n"
           "def _zero():\n    return {\"a\": 0, \"b\": 0}\n"
           "t[\"a\"] += 1\ncutoff = now - WINDOW_S * 1000\n")
    assert not violations(src)


def test_d10_mutation_constant_count_with_ddb_source_is_flagged(tmp_path):
    """§ D10: a provider that returns a constant count labelled ``kind: ddb`` fails the check."""
    mod = tmp_path / "fake_provider.py"
    mod.write_text(
        "import contract\n"
        "from providers import _common as c\n\n"
        "TILE_ID = \"safety\"\n\n"
        "def read(env, clients, now, *, vehicles=None):\n"
        "    source = c.ddb_source(\"t-critical-events\")\n"
        "    return {\"all\": contract.figures_ok(TILE_ID, source={\"kind\": \"ddb\", \"ref\": \"t\", \"owner\": \"CMS\"},\n"
        "                                       computed_at=None, counts={\"opened_24h\": 3, \"open_now\": 2})}\n",
        encoding="utf-8",
    )
    found = violations(mod.read_text(encoding="utf-8"), mod.name)
    assert any("fake_provider.py:9 literal 3" in f for f in found), found
    assert any("literal 2" in f for f in found), found


def test_no_numeric_literals_in_provider_counts():
    files = sorted(glob.glob(os.path.join(PROVIDERS_DIR, "*.py")))
    assert files
    found = []
    for path in files:
        with open(path, encoding="utf-8") as fh:
            found += violations(fh.read(), os.path.basename(path))
    assert not found, found
