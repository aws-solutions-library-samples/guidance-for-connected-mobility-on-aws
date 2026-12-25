# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Core deployment code does not import SDV-owned code (spec 2026-12-17-platform-core-modules).

The OTA, OTA detection, CS portal UI and subscriptions stacks, the OTA-only dependency layer
(``stacks._ota_deps_layer``, inventory § 9), ``services.command_center`` (D9) and the ``services/ota*`` packages move
to the SDV repo. Any import of them from ``deployment/`` (outside ``shared/``) is a failure. Stack tests under
``deployment/stacks/tests/`` are scanned too: tests must not import SDV code either. ``deployment/tests/`` (these
source-reading skeletons) and ``deployment/scripts/tests/`` are skipped, as are ``.venv`` and ``cdk.out``. ``TODAY_ALLOWED`` lists
``"<path relative to deployment>:<line>"`` entries tolerated for now; it is empty, so this test is red until the
move lands.

This test reads source only and does not need ``shared/``; the ``sys.path`` line keeps it in step with the other
tests in this directory.
"""
import ast
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SHARED = REPO / "shared"
sys.path.insert(0, str(SHARED / "python"))

DEPLOYMENT = REPO / "deployment"
FORBIDDEN_MODULES = {
    "stacks.ota_stack",
    "stacks.ota_detection",  # the module's name on main (deployment/stacks/ota_detection.py)
    "stacks.ota_detection_stack",
    "stacks.connected_services_ui_stack",
    "stacks.subscriptions_stack",
    "stacks._ota_deps_layer",
    "services.command_center",
}
SKIP_DIRS = {".venv", "cdk.out", "shared", "node_modules", "__pycache__", "build"}
# Test directories skipped by their path relative to deployment/. deployment/stacks/tests/ is scanned.
SKIP_TEST_DIRS = {("tests",), ("scripts", "tests")}
TODAY_ALLOWED: set = set()


def is_forbidden(module: str) -> bool:
    parts = module.split(".")
    for i in range(1, len(parts) + 1):
        if ".".join(parts[:i]) in FORBIDDEN_MODULES:
            return True
    return len(parts) >= 2 and parts[0] == "services" and parts[1].startswith("ota")


def _package_of(path: Path) -> list:
    return list(path.relative_to(DEPLOYMENT).parent.parts)


def _imported_modules(node, path: Path):
    """Yield every dotted module name an import node can bind, including ``from pkg import mod``."""
    if isinstance(node, ast.Import):
        for alias in node.names:
            yield alias.name
    elif isinstance(node, ast.ImportFrom):
        if node.level:
            package = _package_of(path)
            base = package[: len(package) - (node.level - 1)] if node.level > 1 else package
            prefix = ".".join(base + ([node.module] if node.module else []))
        else:
            prefix = node.module or ""
        yield prefix
        for alias in node.names:
            yield f"{prefix}.{alias.name}" if prefix else alias.name
    elif isinstance(node, ast.Call):
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
        if name in {"import_module", "__import__"} and node.args and isinstance(node.args[0], ast.Constant):
            if isinstance(node.args[0].value, str):
                yield node.args[0].value


def _python_files():
    for path in sorted(DEPLOYMENT.rglob("*.py")):
        rel_parts = path.relative_to(DEPLOYMENT).parts[:-1]
        if any(part in SKIP_DIRS or part.startswith("cdk.out") for part in rel_parts):
            continue
        if any(rel_parts[: len(skip)] == skip for skip in SKIP_TEST_DIRS):
            continue
        yield path


def find_offenders() -> list:
    offenders = []
    for path in _python_files():
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except (SyntaxError, UnicodeDecodeError) as exc:
            offenders.append(f"{path.relative_to(DEPLOYMENT)}:0 could not parse ({exc})")
            continue
        for node in ast.walk(tree):
            for module in _imported_modules(node, path):
                if is_forbidden(module):
                    where = f"{path.relative_to(DEPLOYMENT)}:{node.lineno}"
                    if where not in TODAY_ALLOWED:
                        offenders.append(f"{where} imports {module}")
                    break
    return offenders


def test_deployment_does_not_import_sdv_code():
    assert DEPLOYMENT.is_dir(), DEPLOYMENT
    offenders = find_offenders()
    assert not offenders, "deployment/ imports SDV-owned code:\n" + "\n".join(offenders)


def test_scan_covers_stack_tests_and_skips_venv_and_cdk_out():
    files = [p.relative_to(DEPLOYMENT).parts for p in _python_files()]
    assert any(parts[:2] == ("stacks", "tests") for parts in files), "deployment/stacks/tests/ is not scanned"
    assert not any(parts[0] in {".venv", "cdk.out"} or parts[0].startswith("cdk.out") for parts in files)
    assert not any(parts[:1] == ("tests",) for parts in files)


def test_forbidden_set_names_the_ota_layer_and_command_center():
    for module in ("stacks._ota_deps_layer", "services.command_center", "services.command_center.handler",
                   "stacks.ota_stack", "services.ota_ce_forwarder"):
        assert is_forbidden(module), module
    for module in ("stacks.commands_stack", "services.commands", "stacks.ui_stack"):
        assert not is_forbidden(module), module
