# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Guards for ``conftest.py`` in this directory, which deletes CDK synth output folders.

Each ``App`` built without ``outdir`` synthesizes into a new ``cdk.out<random>`` folder in
the node temp dir, and aws-cdk-lib only deletes those when its jsii kernel exits, so a stack
test run used to hold every synth's folder until it ended and often left them behind.

These tests pin that:

1. a stack test run deletes its synth folders module by module, including the last
   module's; the folders of Apps built during collection are gone before any test runs;
   the session hook deletes what modules outside this directory left, in a failing session
   too; a module's own folders survive until that module is done; another run's folders
   are never touched; and none of it changes ``sys.path`` or ``sys.modules`` while tests run;
2. a failing cleanup (the errors a dead jsii kernel raises) warns rather than turning a
   passing test into an error, and changes no import path either;
3. the conftest changes neither ``sys.path`` nor what any collected module resolves to
   (a stacks-wide conftest that put ``deployment/scripts`` first on ``sys.path`` was
   removed in b7a6be654), and imports nothing beyond ``sys``, ``warnings`` and ``pytest``;
4. no stack test calls ``App``/``Stack``/``Stage`` directly at import time, or uses a temp
   dir call that leaves its result behind (the ``cdkout-*`` folders).

Tests 1-3 run pytest in subprocesses, so they take a few seconds each.
"""
import ast
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_CONFTEST = _HERE / "conftest.py"
_DEPLOYMENT = _HERE.parents[1]

# A folder another run's kernel is still writing. The cleanup must never delete it.
_PEER_FOLDER = "cdk.outPEERRUN"

# Shared by the probe modules: list this run's synth folders and record observations.
_PROBE_HELPERS = '''
import json
import os
import sys

def outdirs():
    tmp = os.path.realpath(os.environ["TMPDIR"])
    return sorted(
        n for n in os.listdir(tmp)
        if n.startswith(("cdk.out", "cdkout")) and n != os.environ["CMS_OUTDIR_PROBE_PEER"]
    )

def record(key, value):
    path = os.environ["CMS_OUTDIR_PROBE_RECORD"]
    data = json.load(open(path)) if os.path.exists(path) else {}
    data[key] = value
    with open(path, "w") as fh:
        json.dump(data, fh)
'''

# Runs first (sorted by name). Its App is built during collection and never synthesized.
_PROBE_MODULE_IMPORT_TIME = _PROBE_HELPERS + '''
import aws_cdk as cdk


def _build():
    return cdk.App()


_FOLDER = _build().outdir


def test_an_app_built_during_collection_has_no_folder_left():
    record("import_time_folder_exists", os.path.isdir(_FOLDER))
'''

_PROBE_MODULE_A = _PROBE_HELPERS + '''
import aws_cdk as cdk
import pytest
from aws_cdk import aws_sqs as sqs
from aws_cdk.assertions import Template


@pytest.fixture(scope="module")
def two_stack_app():
    app = cdk.App()
    first = cdk.Stack(app, "First")
    sqs.Queue(first, "Queue")
    second = cdk.Stack(app, "Second")
    sqs.Queue(second, "Queue")
    return first, second


def test_first_stack_and_an_app_of_its_own(two_stack_app):
    record("sys_path_a", sys.path)
    Template.from_stack(two_stack_app[0]).resource_count_is("AWS::SQS::Queue", 1)
    own = cdk.App()
    sqs.Queue(cdk.Stack(own, "Own"), "Queue")
    own.synth()
    record("module_a_during", outdirs())


def test_second_stack_is_first_read_from_the_module_apps_folder(two_stack_app):
    # Second's template file is read for the first time here, from the folder the
    # module-scoped app synthesized into during the previous test.
    Template.from_stack(two_stack_app[1]).resource_count_is("AWS::SQS::Queue", 1)
'''


def _probe_module_starting(key: str) -> str:
    return _PROBE_HELPERS + f'''
import aws_cdk as cdk
from aws_cdk import aws_sqs as sqs


def test_the_previous_modules_folders_are_gone():
    record("{key}", outdirs())
    record("sys_path_{key}", sys.path)
    app = cdk.App()
    sqs.Queue(cdk.Stack(app, "S"), "Queue")
    app.synth()
'''


# Outside the conftest's directory, like the deployment/stacks/test_*.py modules. One test
# fails on purpose so the session hook is checked in a failing session.
_PROBE_OUTSIDE = _PROBE_HELPERS + '''
import aws_cdk as cdk
from aws_cdk import aws_sqs as sqs


def test_a_module_the_conftest_does_not_cover():
    app = cdk.App()
    sqs.Queue(cdk.Stack(app, "Outside"), "Queue")
    app.synth()
    record("outside_folder", os.path.basename(app.outdir))


def test_fails_on_purpose():
    assert False, "probe: this session must end with a failure"
'''

# Snapshots import state at collection (before the conftest's hooks) and at the very end.
_PROBE_RUNNER = _PROBE_HELPERS + '''
import pytest

_COLLECTED = {}


def _modules():
    return {name: getattr(mod, "__file__", None) for name, mod in list(sys.modules.items())}


def _is_project_file(path):
    # aws-cdk-lib registers some of its own lazily loaded modules under a second name
    # during synth (e.g. aws_cdk.aws_kms._private); only a project file under another
    # name (e.g. "_lib" pointing at the conftest) is a redirect.
    roots = {os.path.realpath(p) + os.sep for p in (sys.prefix, sys.base_prefix)}
    return bool(path) and not any(os.path.realpath(path).startswith(r) for r in roots)


class Snapshots:
    @pytest.hookimpl(tryfirst=True)
    def pytest_collection_finish(self, session):
        _COLLECTED.update(_modules())
        record("sys_path_collected", list(sys.path))
        record("hooks_collected", [len(sys.meta_path), len(sys.path_hooks)])

    @pytest.hookimpl(tryfirst=True)
    def pytest_sessionfinish(self, session, exitstatus):
        record("session_end_before_hook", outdirs())


class SessionEndAfter:
    @pytest.hookimpl(trylast=True)
    def pytest_sessionfinish(self, session, exitstatus):
        record("session_end_after_hook", outdirs())
        record("sys_path_end", list(sys.path))
        record("hooks_end", [len(sys.meta_path), len(sys.path_hooks)])
        now = _modules()
        record("modules_changed", sorted(
            n for n in _COLLECTED if n in now and now[n] != _COLLECTED[n]
        ))
        record("modules_aliased", sorted(
            n for n in now
            if n not in _COLLECTED and getattr(sys.modules[n], "__name__", n) != n
            and _is_project_file(getattr(sys.modules[n], "__file__", None))
        ))


sys.exit(pytest.main(
    [*sys.argv[1:], "-q", "-p", "no:cacheprovider"],
    plugins=[Snapshots(), SessionEndAfter()],
))
'''

# Dumps sys.path, every loaded module's file and the loaded conftests after collection,
# before any conftest hook for that event runs.
_COLLECT_RUNNER = '''
import importlib.util
import json
import sys

import pytest


class Dump:
    @pytest.hookimpl(tryfirst=True)
    def pytest_collection_finish(self, session):
        modules = {
            name: getattr(mod, "__file__", None)
            for name, mod in list(sys.modules.items())
            if getattr(mod, "__file__", None)
        }
        conftests = sorted(
            getattr(p, "__file__", "") for p in session.config.pluginmanager.get_plugins()
            if str(getattr(p, "__file__", "")).endswith("conftest.py")
        )
        spec = importlib.util.find_spec("_lib")
        with open(sys.argv[1], "w") as fh:
            json.dump({
                "sys_path": list(sys.path),
                "modules": modules,
                "conftests": conftests,
                "_lib": spec.origin if spec else None,
                "items": len(session.items),
            }, fh)


sys.exit(pytest.main(
    ["stacks/tests", "--collect-only", "-q", "-p", "no:cacheprovider"] + sys.argv[2:],
    plugins=[Dump()],
))
'''


def _env(**extra: str) -> dict:
    return {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", **extra}


def _run_probe(tmp_path: Path, modules: dict, *, outside: str = "") -> tuple:
    """Run probe modules under a copy of the conftest, with the kernel's temp dir
    redirected to a private folder so other windows' synths can't be counted."""
    tests_dir = tmp_path / "probe" / "tests"
    tests_dir.mkdir(parents=True)
    shutil.copyfile(_CONFTEST, tests_dir / "conftest.py")
    for name, text in modules.items():
        (tests_dir / name).write_text(text)
    args = [str(tests_dir)]
    if outside:
        outside_dir = tmp_path / "probe" / "outside"
        outside_dir.mkdir()
        (outside_dir / "test_outside.py").write_text(outside)
        args.append(str(outside_dir))
    kernel_tmp = tmp_path / "T"
    kernel_tmp.mkdir()
    peer = kernel_tmp / _PEER_FOLDER
    peer.mkdir()
    (peer / "manifest.json").write_text("{}")
    record = tmp_path / "record.json"
    proc = subprocess.run(
        [sys.executable, "-c", _PROBE_RUNNER, *args],
        cwd=tests_dir.parent,
        env=_env(
            TMPDIR=str(kernel_tmp),
            CMS_OUTDIR_PROBE_RECORD=str(record),
            CMS_OUTDIR_PROBE_PEER=_PEER_FOLDER,
        ),
        capture_output=True,
        text=True,
        timeout=600,
    )
    seen = json.loads(record.read_text()) if record.exists() else {}
    return proc, seen, peer, proc.stdout[-4000:] + proc.stderr[-2000:]


def _summary(stdout: str) -> str:
    lines = [line for line in stdout.splitlines() if re.search(r"\d+ (passed|failed)", line)]
    return lines[-1] if lines else ""


def _assert_import_state_unchanged(seen: dict) -> None:
    baseline = seen["sys_path_collected"]
    paths = {k: v for k, v in seen.items() if k.startswith("sys_path_")}
    assert all(v == baseline for v in paths.values()), f"sys.path changed during the run: {paths}"
    assert seen["hooks_end"] == seen["hooks_collected"], seen
    assert seen["modules_changed"] == [], f"modules re-pointed during the run: {seen['modules_changed']}"
    assert seen["modules_aliased"] == [], f"modules aliased during the run: {seen['modules_aliased']}"


def test_a_stack_test_run_deletes_its_synth_folders_module_by_module(tmp_path):
    proc, seen, peer, output = _run_probe(
        tmp_path,
        {
            "test_probe_0_import_time.py": _PROBE_MODULE_IMPORT_TIME,
            "test_probe_a.py": _PROBE_MODULE_A,
            "test_probe_b.py": _probe_module_starting("module_b_start"),
            "test_probe_c.py": _probe_module_starting("module_c_start"),
        },
        outside=_PROBE_OUTSIDE,
    )

    # Every probe test ran and only the deliberate failure failed: the second test in
    # module A could still read the module-scoped app's folder, so nothing was deleted
    # before its module finished.
    assert proc.returncode == 1, output
    assert re.search(r"\b1 failed, 6 passed\b", _summary(proc.stdout)), output
    assert "test_fails_on_purpose" in output and "probe: this session must end" in output, output
    # The synth folders really land in the redirected temp dir (else every "== []"
    # below would pass with nothing ever created there).
    assert len(seen["module_a_during"]) >= 2, seen
    assert seen["import_time_folder_exists"] is False, "an import-time App's folder outlived collection"
    assert seen["module_b_start"] == [], f"module A's synth folders outlived it: {seen}"
    assert seen["module_c_start"] == [], f"module B's synth folders outlived it: {seen}"
    # Before the session hook runs, only the uncovered module's folder is left, so the
    # last covered module was cleaned by its own teardown...
    assert seen["session_end_before_hook"] == [seen["outside_folder"]], seen
    # ...and the session hook removed the uncovered module's folder, in a failing session.
    assert seen["session_end_after_hook"] == [], f"synth folders left at the end: {seen}"
    assert (peer / "manifest.json").is_file(), "the cleanup deleted another run's folder"
    # Collection-end, module-teardown and session cleanups changed no import state.
    _assert_import_state_unchanged(seen)


def _probe_module_breaking_cleanup(raise_expr: str) -> str:
    return _PROBE_HELPERS + f'''
import aws_cdk as cdk
from aws_cdk import aws_sqs as sqs
from aws_cdk import cx_api


def _kernel_is_gone():
    raise {raise_expr}


def test_synth_then_lose_the_kernel():
    app = cdk.App()
    sqs.Queue(cdk.Stack(app, "S"), "Queue")
    app.synth()
    # Stands in for a dead kernel: from now on every cleanup call raises.
    cx_api.CloudAssembly.cleanup_temporary_directories = staticmethod(_kernel_is_gone)
'''


# What jsii raises when the kernel is gone: writing to its stdin (BrokenPipeError), reading
# a reply it never finished (JSONDecodeError), or an error the kernel itself reported.
_KERNEL_ERRORS = {
    "BrokenPipeError": 'BrokenPipeError(32, "Broken pipe")',
    "JSONDecodeError": 'json.JSONDecodeError("probe: no reply", "", 0)',
    "RuntimeError": 'RuntimeError("probe: kernel error")',
}


def test_a_failing_cleanup_warns_instead_of_failing_the_test(tmp_path):
    proc, seen, _peer, output = _run_probe(
        tmp_path,
        {
            f"test_probe_{i}.py": _probe_module_breaking_cleanup(expr)
            for i, expr in enumerate(_KERNEL_ERRORS.values())
        },
    )
    assert proc.returncode == 0, output
    assert re.search(r"\b3 passed\b", _summary(proc.stdout)), output
    assert "error" not in _summary(proc.stdout), output
    for name in _KERNEL_ERRORS:
        assert f"could not delete this run's CDK synth folders: {name}(" in output, (name, output)
    _assert_import_state_unchanged(seen)


def _collect(tmp_path: Path, label: str, *extra: str) -> dict:
    out = tmp_path / f"{label}.json"
    proc = subprocess.run(
        [sys.executable, "-c", _COLLECT_RUNNER, str(out), *extra],
        cwd=_DEPLOYMENT,
        env=_env(),
        capture_output=True,
        text=True,
        timeout=600,
    )
    assert proc.returncode == 0, f"{label}: {proc.stdout[-3000:]}{proc.stderr[-2000:]}"
    return json.loads(out.read_text())


def test_the_conftest_changes_neither_sys_path_nor_any_import(tmp_path):
    """Collect every stack test with and without conftests and compare the results.

    One warm-up collection runs first: some test modules create gitignored folders at
    import time that others check for, so the first collection in a fresh checkout counts
    different items from every later one. The compared runs go one after the other."""
    _collect(tmp_path, "warm-up")
    with_ = _collect(tmp_path, "with")
    without = _collect(tmp_path, "without", "--noconftest")

    # Anti-vacuity: the first run loaded exactly this conftest and the second none, so
    # the comparison measures this file and nothing else.
    assert [Path(p).resolve() for p in with_["conftests"]] == [_CONFTEST], with_["conftests"]
    assert without["conftests"] == [], without["conftests"]
    assert Path(with_["modules"].pop("conftest")).resolve() == _CONFTEST
    assert "conftest" not in without["modules"]
    assert with_["items"] == without["items"] > 1000

    assert with_["sys_path"] == without["sys_path"]
    assert with_["_lib"] == without["_lib"]
    changed = sorted(
        name
        for name in set(with_["modules"]) | set(without["modules"])
        if with_["modules"].get(name) != without["modules"].get(name)
    )
    assert changed == [], f"modules loaded or resolved differently with the conftest: {changed}"


def test_the_conftest_imports_nothing_that_could_shadow_a_project_module():
    tree = ast.parse(_CONFTEST.read_text())
    top_level, nested = set(), set()
    pending = [(node, False) for node in tree.body]
    while pending:
        node, in_function = pending.pop()
        names = set()
        if isinstance(node, ast.Import):
            names = {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, "relative import in the conftest"
            names = {node.module}
        (nested if in_function else top_level).update(names)
        inside = in_function or isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda))
        pending.extend((child, inside) for child in ast.iter_child_nodes(node))
    assert top_level == {"sys", "warnings", "pytest"}, sorted(top_level)
    assert nested <= {"aws_cdk"}, sorted(nested)

    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            assert not (
                node.value.id == "sys"
                and node.attr in {"path", "meta_path", "path_hooks", "path_importer_cache"}
            ), f"conftest line {node.lineno} touches sys.{node.attr}"
        if isinstance(node, ast.Name):
            assert node.id not in {"__import__", "importlib", "site", "vars"}, (
                f"conftest line {node.lineno} uses {node.id}"
            )


def _stack_test_files() -> list:
    in_tests = sorted(p for p in _HERE.rglob("*.py") if "__pycache__" not in p.parts)
    at_stacks = sorted(_HERE.parent.glob("test_*.py"))
    assert len(in_tests) > 50 and len(at_stacks) > 15, (len(in_tests), len(at_stacks))
    return in_tests + at_stacks


def _callee(node: ast.Call) -> str:
    func = node.func
    if isinstance(func, ast.Attribute):
        return func.attr
    return func.id if isinstance(func, ast.Name) else ""


def _aliases(tree: ast.Module, module: str, names: set) -> set:
    """``names`` plus the local names they are imported under from ``module``."""
    found = set(names)
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == module:
            found |= {alias.asname for alias in node.names if alias.name in names and alias.asname}
    return found


def _is_main_guard(node: ast.AST) -> bool:
    test = getattr(node, "test", None)
    return (
        isinstance(node, ast.If)
        and isinstance(test, ast.Compare)
        and isinstance(test.left, ast.Name)
        and test.left.id == "__name__"
        and any(isinstance(c, ast.Constant) and c.value == "__main__" for c in test.comparators)
    )


def _import_time_nodes(tree: ast.Module):
    """Yield every node that runs at import: module and class bodies, decorators and
    argument defaults, but not function bodies or ``if __name__ == "__main__":`` blocks."""
    pending = list(tree.body)
    while pending:
        node = pending.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            pending.extend(node.decorator_list)
            pending.extend(node.args.defaults + [d for d in node.args.kw_defaults if d])
            continue
        if isinstance(node, ast.Lambda) or _is_main_guard(node):
            continue
        yield node
        pending.extend(ast.iter_child_nodes(node))


def test_no_stack_test_calls_app_stack_or_stage_at_import_time():
    """Direct (or aliased) ``App``/``Stack``/``Stage`` calls at import time. ``App()``
    creates its synth folder when constructed and the conftest deletes it when collection
    ends, so a synth deferred to a test fails with ENOENT. Build Apps inside tests or
    fixtures. Apps built at import through a helper aren't seen here; the probe in
    ``test_a_stack_test_run_deletes_its_synth_folders_module_by_module`` pins that their
    folders are gone before any test runs, so such a test fails every time, not by order."""
    offenders = []
    for path in _stack_test_files():
        tree = ast.parse(path.read_text())
        names = _aliases(tree, "aws_cdk", {"App", "Stack", "Stage"})
        offenders += [
            f"{path.relative_to(_DEPLOYMENT)}:{node.lineno}"
            for node in _import_time_nodes(tree)
            if isinstance(node, ast.Call) and _callee(node) in names
        ]
    assert offenders == [], offenders


def test_stack_tests_make_temp_dirs_only_in_ways_that_delete_them():
    """No ``tempfile.mkdtemp``/``mkstemp`` calls (under any import alias) and no
    ``TemporaryDirectory(delete=...)``: their results stay behind unless the test deletes
    them by hand, which is how ``cdkout-*`` synth folders were left behind. Use
    ``tempfile.TemporaryDirectory()`` or pytest's ``tmp_path``."""
    offenders = []
    for path in _stack_test_files():
        tree = ast.parse(path.read_text())
        leaking = _aliases(tree, "tempfile", {"mkdtemp", "mkstemp"})
        keeping = _aliases(tree, "tempfile", {"TemporaryDirectory"})
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            name = _callee(node)
            if name in leaking or (name in keeping and any(
                kw.arg == "delete" and not (isinstance(kw.value, ast.Constant) and kw.value.value is True)
                for kw in node.keywords
            )):
                offenders.append(f"{path.relative_to(_DEPLOYMENT)}:{node.lineno}")
    assert offenders == [], offenders
