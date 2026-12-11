# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for scripts/lib/run_mirror_ci.py (issue 2026-12-11-mirror-lint-tech-md).

    python3 -m pytest scripts/lib/test_run_mirror_ci.py -v
"""
from __future__ import annotations

import importlib.util
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

yaml = pytest.importorskip("yaml")

_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT = _ROOT / "scripts" / "lib" / "run_mirror_ci.py"


def _mod():
    spec = importlib.util.spec_from_file_location("run_mirror_ci", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _stage(tmp_path: Path, workflow: str, files: dict[str, str]) -> Path:
    stage = tmp_path / "stage"
    (stage / ".github" / "workflows").mkdir(parents=True)
    (stage / ".github" / "workflows" / "lint.yml").write_text(textwrap.dedent(workflow))
    for rel, body in files.items():
        p = stage / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(textwrap.dedent(body))
    return stage


def _run(stage: Path, *extra: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(_SCRIPT), str(stage), *extra],
                          capture_output=True, text=True, timeout=120)


_WF = """
    name: Lint
    jobs:
      other:
        runs-on: ubuntu-latest
        steps:
          - uses: actions/checkout@v4
          - name: shell only
            run: echo not python
      sim:
        runs-on: ubuntu-latest
        steps:
          - name: suite
            env:
              PYTHONPATH: services
            run: python3 -m pytest services/pkg/tests -q -p no:cacheprovider
"""
_PKG = {
    "services/pkg/__init__.py": "",
    "services/pkg/mod.py": "VALUE = 1\n",
    # Imports through PYTHONPATH=services (step env) and reads a data file by path.
    "services/pkg/tests/test_reads.py": """
        from pathlib import Path
        from pkg.mod import VALUE

        def test_reads_data():
            assert VALUE == 1
            assert (Path(__file__).resolve().parents[3] / "docs" / "notes.md").read_text()
    """,
}


class TestStepSelection:
    def test_repo_workflow_runs_the_simulation_suite_with_pythonpath(self):
        todo, skipped = _mod().steps(yaml.safe_load((_ROOT / ".github/workflows/lint.yml").read_text()))
        sim = [s for s in todo if "services/simulation/tests" in s["run"]]
        assert len(sim) == 1, [s["run"] for s in todo]
        assert sim[0]["env"] == {"PYTHONPATH": "services"}
        jobs = {s["label"].split(" / ")[0] for s in todo}
        assert {"trip-intent-contract", "renderer-parity", "transform-manifest-contract"} <= jobs
        assert not any("pip install" in s["run"] for s in todo)
        assert any("typecheck" in label.lower() or "tsc" in label.lower() for label in skipped)

    def test_only_python_run_steps_are_selected(self):
        todo, skipped = _mod().steps(yaml.safe_load(textwrap.dedent(_WF)))
        assert [s["label"] for s in todo] == ["sim / suite"]
        assert skipped == ["other / shell only"]

    def test_env_and_working_directory_merge(self):
        wf = {"env": {"A": "wf", "B": "wf"},
              "jobs": {"j": {"env": {"B": "job"}, "defaults": {"run": {"working-directory": "sub"}},
                             "steps": [{"run": "python3 x.py", "env": {"C": "step"}},
                                       {"run": "python x.py", "working-directory": "other"}]}}}
        todo, _ = _mod().steps(wf)
        assert todo[0]["env"] == {"A": "wf", "B": "job", "C": "step"}
        assert [s["working_directory"] for s in todo] == ["sub", "other"]


class TestRunner:
    def test_passes_when_the_read_file_ships(self, tmp_path):
        stage = _stage(tmp_path, _WF, {**_PKG, "docs/notes.md": "x\n"})
        r = _run(stage)
        assert r.returncode == 0, r.stdout + r.stderr
        assert "PASS (exit 0): sim / suite" in r.stdout

    def test_fails_when_a_shipped_test_reads_a_stripped_file(self, tmp_path):
        stage = _stage(tmp_path, _WF, _PKG)  # docs/notes.md stripped
        r = _run(stage)
        assert r.returncode == 1, r.stdout + r.stderr
        assert "FAIL" in r.stdout and "FileNotFoundError" in r.stdout

    def test_step_env_is_applied_and_caller_pythonpath_is_not(self, tmp_path, monkeypatch):
        wf = _WF.replace("env:\n              PYTHONPATH: services\n            ", "")
        stage = _stage(tmp_path, wf, {**_PKG, "docs/notes.md": "x\n"})
        monkeypatch.setenv("PYTHONPATH", str(stage / "services"))
        r = _run(stage)
        assert r.returncode == 1, "caller's PYTHONPATH leaked into the step"

    def test_stage_dir_is_not_modified(self, tmp_path):
        stage = _stage(tmp_path, _WF, {**_PKG, "docs/notes.md": "x\n"})
        before = sorted(p.relative_to(stage) for p in stage.rglob("*"))
        _run(stage)
        assert sorted(p.relative_to(stage) for p in stage.rglob("*")) == before

    def test_runs_in_a_git_repo_with_one_commit(self, tmp_path):
        wf = """
            jobs:
              j:
                steps:
                  - run: python3 -c "import subprocess as s; assert s.check_output(['git','rev-list','--count','HEAD']).strip()==b'1'"
        """
        r = _run(_stage(tmp_path, wf, {}))
        assert r.returncode == 0, r.stdout + r.stderr

    def test_python_option_keeps_the_venv(self, tmp_path):
        """--python pointing at a venv must see the venv's packages (a symlinked python3 lost them)."""
        venv = tmp_path / "venv"
        subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(venv)], check=True, timeout=120)
        site = next(venv.glob("lib/python*/site-packages"))
        (site / "mirror_ci_marker.py").write_text("OK = 1\n")
        wf = "jobs:\n  j:\n    steps:\n      - run: python3 -c 'import mirror_ci_marker'\n"
        r = _run(_stage(tmp_path, wf, {}), "--python", str(venv / "bin" / "python"))
        assert r.returncode == 0, r.stdout + r.stderr

    def test_a_hung_step_fails_at_the_job_timeout(self, tmp_path, monkeypatch):
        wf = ("jobs:\n  j:\n    timeout-minutes: 0.02\n    steps:\n"
              "      - run: python3 -c 'import time; time.sleep(60)'\n")
        r = _run(_stage(tmp_path, wf, {}))
        assert r.returncode == 1, r.stdout + r.stderr
        assert "FAIL (exit 124)" in r.stdout and "timed out" in r.stdout

    def test_missing_workflow_is_a_setup_error(self, tmp_path):
        (tmp_path / "empty").mkdir()
        assert _run(tmp_path / "empty").returncode == 2

    def test_no_python_steps_is_a_setup_error(self, tmp_path):
        wf = "jobs:\n  j:\n    steps:\n      - run: echo hi\n"
        assert _run(_stage(tmp_path, wf, {})).returncode == 2
