"""The FI handler imports every module it names when run from the Lambda asset's flat layout.

The asset is `services/fleet_intelligence` copied flat (`ui_stack.py`, FleetIntelligenceFunction:
`Code.from_asset("../services/fleet_intelligence", exclude=[...])`, handler `index.handler`). In
that layout `from services.fleet_intelligence import ...` fails and `index.py` falls back to plain
`import <name>` lines. Every other test imports from the repo root, so a module listed in the
repo-root line but missing from the fallback passes them all and raises `NameError` once deployed
(AVX stage C task 6.6 / stage D Group 7 finding H2: `recall_source` was missing, so every recall
and warranty route and `refresh-recall-cache` would fail live).

The names checked are read from `index.py`'s own repo-root import lines, so adding a module there
without a fallback fails this test. The import runs in a child interpreter with `-I` and its
working directory outside the repo, so the repo-root path can't satisfy it; the child also reports
whether any `services` module got loaded, which must be false.
"""

from __future__ import annotations

import ast
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

_PKG = Path(__file__).resolve().parents[1]
_INDEX = _PKG / "index.py"

# The FleetIntelligenceFunction asset's own `exclude` list (ui_stack.py).
_ASSET_EXCLUDES = ("tests", "__pycache__", "*.pyc", ".pytest_cache", ".ruff_cache", ".mypy_cache", "*.md")


def _repo_root_import_names() -> list[str]:
    """Names bound by index.py's module-level `from services.fleet_intelligence[...] import` lines."""
    tree = ast.parse(_INDEX.read_text())
    names: list[str] = []
    for node in tree.body:
        if not isinstance(node, ast.Try):
            continue
        for stmt in node.body:
            if isinstance(stmt, ast.ImportFrom) and (stmt.module or "").startswith("services.fleet_intelligence"):
                names.extend(alias.asname or alias.name for alias in stmt.names)
    return names


def _flat_copy(tmp_path: Path) -> Path:
    dst = tmp_path / "asset"
    shutil.copytree(_PKG, dst, ignore=shutil.ignore_patterns(*_ASSET_EXCLUDES))
    return dst


def _child_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("AWS_") and k != "PYTHONPATH"}
    env.update(
        AWS_ACCESS_KEY_ID="testing",
        AWS_SECRET_ACCESS_KEY="testing",
        AWS_DEFAULT_REGION="us-west-2",
        AWS_ENDPOINT_URL="http://127.0.0.1:1",
    )
    return env


def test_index_repo_root_import_names_are_read():
    names = _repo_root_import_names()
    # Anti-vacuity: the AST walk found the real import lines, including the module H2 was about.
    assert "recall_source" in names
    assert "groundings" in names
    assert "weakest_provenance" in names
    assert len(names) >= 11


def test_every_repo_root_import_is_bound_in_the_flat_asset_layout(tmp_path):
    asset = _flat_copy(tmp_path)
    assert not (asset / "tests").exists()
    names = _repo_root_import_names()
    script = (
        "import json, sys\n"
        f"sys.path.insert(0, {str(asset)!r})\n"
        "import index\n"
        f"names = {names!r}\n"
        "print(json.dumps({\n"
        "    'missing': [n for n in names if not hasattr(index, n)],\n"
        "    'services_loaded': sorted(m for m in sys.modules if m == 'services' or m.startswith('services.')),\n"
        "    'index_file': index.__file__,\n"
        "}))\n"
    )
    result = subprocess.run(
        [sys.executable, "-I", "-c", script],
        cwd=tmp_path,
        env=_child_env(),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, f"flat import failed:\nstdout={result.stdout}\nstderr={result.stderr}"
    out = json.loads(result.stdout.strip().splitlines()[-1])
    # The flat path really ran: nothing came from the repo-root package.
    assert out["services_loaded"] == []
    assert Path(out["index_file"]).resolve() == (asset / "index.py").resolve()
    assert out["missing"] == [], f"bound at the repo root but not in the Lambda asset: {out['missing']}"



_PREFIX = "services.fleet_intelligence"


def _bindings(stmts: list[ast.stmt], *, repo_root: bool) -> set[tuple[str, str]]:
    """(bound name, what it is) for the import statements in `stmts`.

    Repo-root form `from services.fleet_intelligence[.m] import x [as y]` and flat form
    `import x [as y]` / `from m import x [as y]` both reduce to (`y`, `m.x` or `x`).
    """
    out: set[tuple[str, str]] = set()
    for stmt in stmts:
        if isinstance(stmt, ast.ImportFrom):
            module = stmt.module or ""
            if repo_root:
                if not module.startswith(_PREFIX):
                    continue
                module = module[len(_PREFIX):].lstrip(".")
            for alias in stmt.names:
                what = f"{module}.{alias.name}" if module else alias.name
                out.add((alias.asname or alias.name, what))
        elif isinstance(stmt, ast.Import) and not repo_root:
            for alias in stmt.names:
                out.add((alias.asname or alias.name, alias.name))
    return out


def _guarded_imports() -> list[tuple[str, int, set, set]]:
    """Every try whose body imports from the repo-root package, in every runtime module."""
    found = []
    for path in sorted(_PKG.glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text())):
            if not isinstance(node, ast.Try):
                continue
            body = _bindings(node.body, repo_root=True)
            if not body:
                continue
            fallback: set[tuple[str, str]] = set()
            for handler in node.handlers:
                fallback |= _bindings(handler.body, repo_root=False)
            found.append((path.name, node.lineno, body, fallback))
    return found


def test_every_flat_fallback_binds_the_same_names_to_the_same_things():
    """Module-level and lazy imports alike: the flat fallback binds exactly what the repo-root
    import binds. The runtime check above covers index.py's module-level names; this covers the
    lazy imports inside functions (which run only on some routes) and every other module.
    Review cycle 1 mutant M4 (cpm.py's fallback binding `validate_provenance` instead of
    `weakest_provenance`) passed every FI test before this check.
    """
    guarded = _guarded_imports()
    # Anti-vacuity: index.py's line and recall_source's lazy imports are among those checked.
    assert any(f == "index.py" for f, *_ in guarded)
    assert sum(f == "recall_source.py" for f, *_ in guarded) >= 3
    mismatched = [
        (f, line, sorted(body - fallback), sorted(fallback - body))
        for f, line, body, fallback in guarded
        if body != fallback
    ]
    assert mismatched == [], f"(file, line, repo-root only, fallback only): {mismatched}"
