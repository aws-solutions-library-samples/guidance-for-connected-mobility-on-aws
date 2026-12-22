"""Dockerfile COPY completeness: every local module imported by a Dockerfile-copied .py
file must itself be in the COPY list (services/simulation/Dockerfile).

For each individually-listed .py file and every .py file under a copied directory (skipping
``tests/``), the module is parsed with ``ast``; for each import:
- if its top-level name resolves to a ``.py`` file in ``services/simulation/``, it must
  appear in an individual COPY instruction;
- if its top-level name is a directory under ``services/simulation/``, a ``COPY <dir>/``
  instruction must be present.

Top-level files (``obd_responder.py``, ``obd_pids.py``) cannot be reached via a directory
COPY and must be named explicitly.

Run (CI form, from repo root):
    PYTHONPATH=services python -m pytest -q services/simulation/tests/test_dockerfile_copy_completeness.py

Mutants (each run in a copy under /private/tmp; must fail on their own assertion):
  MUTANT-1: drop ``obd_responder.py`` from COPY → test_every_local_import_is_in_copy_list fails
  MUTANT-2: drop ``obd_pids.py`` from COPY      → test_every_local_import_is_in_copy_list fails
  MUTANT-3: drop ``can_cyclic.py`` from COPY    → test_every_local_import_is_in_copy_list fails
             (imported by scenarios/session.py, a file under the copied scenarios/ directory)
  MUTANT-4: delete ``COPY scenarios/``           → test_every_local_import_is_in_copy_list fails
             (realtime_telemetry_simulator.py imports scenarios.can_binding etc.)
  MUTANT-5: delete ``COPY live_tier/``           → test_every_local_import_is_in_copy_list fails
             (realtime_telemetry_simulator.py imports live_tier.charging_session_writer)
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

_SIM_SRC = Path(__file__).resolve().parent.parent  # services/simulation/


def _copy_file_sources(dockerfile_text: str) -> set[str]:
    """Return the set of individual .py filenames (basenames) listed in COPY instructions."""
    joined = re.sub(r"\\\n\s*", " ", dockerfile_text)
    files: set[str] = set()
    for line in joined.splitlines():
        parts = line.split()
        if not parts or parts[0] != "COPY":
            continue
        # strip flags; args[-1] is the destination, args[:-1] are sources
        args = [p for p in parts[1:] if not p.startswith("--")]
        if len(args) < 2:
            continue
        for src in args[:-1]:
            if src.endswith(".py"):
                files.add(src)
    return files


def _copy_dir_sources(dockerfile_text: str) -> set[str]:
    """Return directory names (without trailing slash) from ``COPY <dir>/`` instructions."""
    joined = re.sub(r"\\\n\s*", " ", dockerfile_text)
    dirs: set[str] = set()
    for line in joined.splitlines():
        parts = line.split()
        if not parts or parts[0] != "COPY":
            continue
        args = [p for p in parts[1:] if not p.startswith("--")]
        if len(args) < 2:
            continue
        for src in args[:-1]:
            if src.endswith("/"):
                dirs.add(src.rstrip("/"))
    return dirs


def _py_files_under_dir(directory: Path) -> list[Path]:
    """All .py files under *directory*, skipping any ``tests/`` subdirectory."""
    result = []
    for f in sorted(directory.rglob("*.py")):
        if "tests" in f.relative_to(directory).parts:
            continue
        result.append(f)
    return result


def _local_module_imports(src_file: Path, sim_root: Path) -> set[str]:
    """Return module names imported by src_file that resolve to .py files in sim_root."""
    tree = ast.parse(src_file.read_text(encoding="utf-8"), filename=str(src_file))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                names.add(top)
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module:
                top = node.module.split(".")[0]
                names.add(top)
    # keep only names that have a corresponding .py file in sim_root (local modules)
    return {n for n in names if (sim_root / f"{n}.py").exists()}


def _local_dir_imports(src_file: Path, sim_root: Path) -> set[str]:
    """Return top-level names imported by src_file that are directories in sim_root."""
    tree = ast.parse(src_file.read_text(encoding="utf-8"), filename=str(src_file))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                names.add(top)
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module:
                top = node.module.split(".")[0]
                names.add(top)
    return {n for n in names if (sim_root / n).is_dir()}


def test_every_local_import_is_in_copy_list() -> None:
    """Every local .py module imported by a Dockerfile-copied file must also be in the COPY list.

    Checks both individually-listed .py files and every .py under a copied directory
    (skipping ``tests/``).  For each import:
    - top-level name resolves to a ``.py`` file → must be named in an individual COPY.
    - top-level name is a directory under services/simulation/ → must be covered by COPY <dir>/.

    Catches missing COPY entries that would cause ModuleNotFoundError in the running
    sim-service container.

    ``realtime_telemetry_simulator.py`` imports ``obd_responder``; ``obd_responder.py``
    imports ``obd_pids``. Both must be in the COPY list or this test fails.

    ``scenarios/session.py`` (under the copied ``scenarios/`` directory) imports
    ``can_cyclic``; it must be in the individual COPY list.

    ``realtime_telemetry_simulator.py`` imports ``scenarios.*`` and ``live_tier.*``; both
    directories must have ``COPY <dir>/`` instructions.
    """
    dockerfile = _SIM_SRC / "Dockerfile"
    assert dockerfile.exists(), f"Dockerfile not found at {dockerfile}"

    text = dockerfile.read_text(encoding="utf-8")
    copied_files = _copy_file_sources(text)
    copied_dirs = _copy_dir_sources(text)
    assert copied_files, "No .py files found in Dockerfile COPY instructions"

    # Collect all files to parse: individually listed + .py files under copied directories
    files_to_parse: list[Path] = []
    for py_name in sorted(copied_files):
        src = _SIM_SRC / py_name
        if src.exists():
            files_to_parse.append(src)
    for dir_name in sorted(copied_dirs):
        d = _SIM_SRC / dir_name
        if d.is_dir():
            files_to_parse.extend(_py_files_under_dir(d))

    missing: list[str] = []
    for src in sorted(set(files_to_parse)):
        rel = str(src.relative_to(_SIM_SRC))
        # Imports resolving to individual .py files must be in copied_files
        for imp in sorted(_local_module_imports(src, _SIM_SRC)):
            if f"{imp}.py" not in copied_files:
                missing.append(
                    f"{rel} imports {imp!r} but {imp}.py is not in the Dockerfile COPY list"
                )
        # Imports resolving to directories must be covered by COPY <dir>/
        for imp in sorted(_local_dir_imports(src, _SIM_SRC)):
            if imp not in copied_dirs:
                missing.append(
                    f"{rel} imports {imp!r} but COPY {imp}/ is not in the Dockerfile"
                )

    assert not missing, (
        "Local modules imported by Dockerfile-copied files are missing from the COPY list:\n"
        + "\n".join(f"  {m}" for m in missing)
        + "\n\nFix: add the missing .py files or COPY <dir>/ instructions to"
        " services/simulation/Dockerfile."
    )
