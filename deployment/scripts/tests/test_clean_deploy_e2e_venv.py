"""The clean-deploy harness provisions tests/e2e/.venv, and S5 skips off `staging` (prompt 358).

Issue: issues/2026-12-16-clean-deploy-e2e-s5-s7-fail-on-fresh-stage/.
T3.7 on a fresh `test` stage failed S5 (the eval-user stack is staging-only) and S7 (no PyYAML in a
hand-made tests/e2e/.venv; nothing in the repo created the venv). Offline: stub interpreters, a fake
stack lookup, no AWS.
"""
from __future__ import annotations

import importlib.util
import os
import re
import subprocess
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[3]
_SCRIPT = _REPO / "deployment" / "scripts" / "provision_e2e_venv.sh"
_HARNESS = _REPO / "deployment" / "scripts" / "run_clean_deploy_test.sh"
_MAKEFILE = _REPO / "deployment" / "Makefile"
_REQS = _REPO / "tests" / "e2e" / "requirements.txt"
_CONSTRAINTS = _REPO / "tests" / "e2e" / "constraints.txt"
_E2E = _REPO / "tests" / "e2e" / "test_clean_deploy.py"

# A stub `python3`: `-m venv DIR` makes DIR/bin/python3 a copy of itself; `-m pip ...` logs and exits
# $STUB_PIP_RC; `-m pip list` prints $STUB_FREEZE; the version check (`-c` naming version_info) exits $STUB_VERSION_RC; any other `-c`
# (the import check) exits $STUB_IMPORT_RC.
_STUB = """#!/bin/sh
echo "$0 $*" >> "$STUB_LOG"
if [ "$1" = "-m" ] && [ "$2" = "venv" ]; then
  mkdir -p "$3/bin" && cp "$0" "$3/bin/python3" && chmod +x "$3/bin/python3"; exit 0
fi
if [ "$1" = "-m" ] && [ "$2" = "pip" ] && [ "$3" = "list" ]; then printf '%b\n' "$STUB_FREEZE"; exit "${STUB_LIST_RC:-0}"; fi
if [ "$1" = "-m" ] && [ "$2" = "pip" ]; then exit "${STUB_PIP_RC:-0}"; fi
if [ "$1" = "-c" ]; then
  case "$2" in *version_info*) exit "${STUB_VERSION_RC:-0}" ;; esac
  exit "${STUB_IMPORT_RC:-0}"
fi
exit 0
"""


def _repo(tmp_path: Path, with_reqs: bool = True, with_constraints: bool = True) -> Path:
    root = tmp_path / "repo"
    (root / "tests" / "e2e").mkdir(parents=True)
    if with_reqs:
        (root / "tests" / "e2e" / "requirements.txt").write_text("-c constraints.txt\nPyYAML==6.0.3\n", encoding="utf-8")
    if with_constraints:
        (root / "tests" / "e2e" / "constraints.txt").write_text("# pins\nsix==1.17.0\n", encoding="utf-8")
    return root


# What the stub venv reports as installed by default: exactly the fake repo's closure.
_CLOSURE = "PyYAML==6.0.3\\nsix==1.17.0"


def _run(tmp_path: Path, root: Path, **env_extra: str) -> tuple[subprocess.CompletedProcess, list[str]]:
    stub = tmp_path / "python3-stub"
    stub.write_text(_STUB, encoding="utf-8")
    stub.chmod(0o755)
    log = tmp_path / "calls.log"
    env = {**os.environ, "E2E_PYTHON": str(stub), "STUB_LOG": str(log), "STUB_FREEZE": _CLOSURE, **env_extra}
    proc = subprocess.run(["bash", str(_SCRIPT), str(root)], env=env, capture_output=True, text=True)
    calls = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
    return proc, calls


def test_missing_venv_is_created_then_requirements_installed_and_imports_checked(tmp_path):
    root = _repo(tmp_path)
    proc, calls = _run(tmp_path, root)
    assert proc.returncode == 0, proc.stderr
    venv = root / "tests" / "e2e" / ".venv"
    assert any(f"-m venv {venv}" in c for c in calls), calls
    pip = [c for c in calls if " -m pip install " in c]
    assert pip and f"-r {root}/tests/e2e/requirements.txt" in pip[0], calls
    imports = [c for c in calls if c.startswith(f"{venv}/bin/python3 -c import ")]
    assert len(imports) == 1, calls
    assert _imported(imports[0]) == _requirement_modules(), imports[0]


# Distribution name -> import name, where they differ.
_IMPORT_NAME = {"pyyaml": "yaml"}


def _requirement_modules() -> set[str]:
    names = set()
    for line in _REQS.read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if line and not line.startswith("-"):
            dist = line.partition("==")[0].strip().lower()
            names.add(_IMPORT_NAME.get(dist, dist))
    return names


def _imported(call: str) -> set[str]:
    stmt = call.split(" -c ", 1)[1]
    assert stmt.startswith("import "), stmt
    return {m.strip() for m in stmt[len("import "):].split(",")}


def test_the_script_import_check_names_exactly_the_requirements():
    """The real script's import line, not the stub's: a fifth requirement needs its import too."""
    text = _SCRIPT.read_text(encoding="utf-8")
    lines = re.findall(r'^"\$\{venv\}/bin/python3" -c "(import [^"]+)"$', text, re.M)
    assert len(lines) == 1, lines
    assert _imported(f"x -c {lines[0]}") == _requirement_modules()


def test_existing_venv_is_not_recreated_but_still_gets_the_requirements(tmp_path):
    root = _repo(tmp_path)
    _run(tmp_path, root)                       # creates it
    (tmp_path / "calls.log").unlink()
    proc, calls = _run(tmp_path, root)
    assert proc.returncode == 0, proc.stderr
    assert not any("-m venv" in c for c in calls), calls
    assert any(" -m pip install " in c for c in calls), calls


@pytest.mark.parametrize("env", [{"STUB_PIP_RC": "1"}, {"STUB_IMPORT_RC": "1"}])
def test_a_failed_install_or_import_fails_the_phase(tmp_path, env):
    proc, _ = _run(tmp_path, _repo(tmp_path), **env)
    assert proc.returncode != 0


@pytest.mark.parametrize("freeze", [
    "PyYAML==6.0.3\\nsix==1.17.0\\ntomli==2.5.0",   # a transitive no file pins (pytest on 3.10)
    "PyYAML==6.0.3\\nsix==1.16.0",                  # a different version
    "PyYAML==6.0.3",                                  # a pinned package missing
])
def test_an_installed_set_other_than_the_pinned_closure_fails(tmp_path, freeze):
    proc, calls = _run(tmp_path, _repo(tmp_path), STUB_FREEZE=freeze)
    assert proc.returncode != 0
    assert "differs from requirements.txt + constraints.txt" in proc.stderr
    assert not any(" -c import " in c and "version_info" not in c for c in calls), calls


def test_the_closure_check_ignores_case_and_comments(tmp_path):
    proc, _ = _run(tmp_path, _repo(tmp_path), STUB_FREEZE="pyyaml==6.0.3\\nSIX==1.17.0")
    assert proc.returncode == 0, proc.stderr


def test_the_closure_check_normalises_separators_in_names(tmp_path):
    """pip freeze prints typing_extensions; a constraint may say typing-extensions (PEP 503 names match)."""
    root = _repo(tmp_path)
    (root / "tests" / "e2e" / "constraints.txt").write_text("typing-extensions==4.16.0\nsix==1.17.0\n", encoding="utf-8")
    proc, _ = _run(tmp_path, root, STUB_FREEZE="PyYAML==6.0.3\\nsix==1.17.0\\ntyping_extensions==4.16.0")
    assert proc.returncode == 0, proc.stderr
    proc, _ = _run(tmp_path, root, STUB_FREEZE="PyYAML==6.0.3\\nsix==1.17.0\\ntyping_extensions==4.16.1")
    assert proc.returncode != 0


def test_an_old_interpreter_fails_before_creating_the_venv(tmp_path):
    root = _repo(tmp_path)
    proc, calls = _run(tmp_path, root, STUB_VERSION_RC="1")
    assert proc.returncode != 0
    assert "older than Python 3.12" in proc.stderr
    assert not any("-m venv" in c or "-m pip" in c for c in calls), calls
    assert not (root / "tests" / "e2e" / ".venv").exists()


def test_an_existing_venv_on_an_old_interpreter_fails_without_installing(tmp_path):
    root = _repo(tmp_path)
    _run(tmp_path, root)                       # creates it
    (tmp_path / "calls.log").unlink()
    proc, calls = _run(tmp_path, root, STUB_VERSION_RC="1")
    assert proc.returncode != 0
    assert "remove it and re-run" in proc.stderr
    assert not any("-m pip" in c for c in calls), calls


@pytest.mark.parametrize("missing", ["requirements", "constraints"])
def test_a_missing_requirements_or_constraints_file_fails_before_creating_anything(tmp_path, missing):
    root = _repo(tmp_path, with_reqs=missing != "requirements", with_constraints=missing != "constraints")
    proc, calls = _run(tmp_path, root)
    assert proc.returncode != 0
    assert calls == []
    assert not (root / "tests" / "e2e" / ".venv").exists()


def _exact_pins(path: Path) -> dict[str, str]:
    pins = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if line and not line.startswith("-"):
            name, sep, version = line.partition("==")
            assert sep and re.fullmatch(r"[0-9][0-9A-Za-z.]*", version), line
            pins[name.strip().lower()] = version
    return pins


def test_requirements_apply_the_constraints_and_every_line_is_an_exact_pin():
    options = [l.strip() for l in _REQS.read_text(encoding="utf-8").splitlines() if l.strip().startswith("-")]
    assert options == ["-c constraints.txt"], options
    constraints = _exact_pins(_CONSTRAINTS)
    assert constraints, "tests/e2e/constraints.txt is empty"
    assert not [l for l in _CONSTRAINTS.read_text(encoding="utf-8").splitlines()
                if l.strip().startswith("-")], "constraints.txt must hold pins only"
    # The whole closure of requirements.txt's pins on Python >= 3.11 (true from 3.11; the script's floor is 3.12), checked live by
    # provision_e2e_venv.sh's post-install comparison; a dropped line here would let that package float.
    assert set(constraints) == {
        "botocore", "certifi", "charset-normalizer", "idna", "iniconfig", "jmespath", "packaging", "pluggy",
        "pygments", "python-dateutil", "s3transfer", "six", "urllib3"}, constraints
    assert not set(constraints) & set(_exact_pins(_REQS)), "a package pinned in both files"


def test_the_install_uses_only_pypi_wheels_and_ignores_operator_pip_config():
    text = _SCRIPT.read_text(encoding="utf-8")
    install = re.findall(r'^(PIP_CONFIG_FILE=/dev/null "\$\{venv\}/bin/python3" -m pip install .*?\n.*)$', text, re.M)
    assert len(install) == 1, install
    for flag in ("--isolated", "--index-url https://pypi.org/simple", "--only-binary :all:", '-r "${requirements}"'):
        assert flag in install[0], flag
    assert "--extra-index-url" not in text and "--trusted-host" not in text
    assert len(re.findall(r"-m pip install", text)) == 1


def test_requirements_are_exact_pins_and_cover_every_e2e_import():
    pins = _exact_pins(_REQS)
    assert {"boto3", "pytest", "requests", "pyyaml"} <= set(pins), pins
    src = _E2E.read_text(encoding="utf-8")
    assert "import yaml" in src  # S7 still needs PyYAML


def test_harness_provisions_the_venv_before_any_deploy_and_stops_on_failure():
    text = _HARNESS.read_text(encoding="utf-8")
    prov = re.search(r'run_phase "provision_e2e_venv" \\\n\s+bash "\$\{DEPLOYMENT_DIR\}/scripts/provision_e2e_venv\.sh" '
                     r'"\$\{REPO_ROOT\}" \\\n\s+\|\| exit 1', text)
    assert prov, "provision_e2e_venv phase missing or not fail-closed"
    assert len(re.findall(r'run_phase "provision_e2e_venv"', text)) == 1
    assert text.index('record_phase "preflight_env" "PASS"') < prov.start()
    for later in ('run_phase "bootstrap_region"', 'run_phase "deploy_all"', 'run_phase "tests_e2e"'):
        assert prov.start() < text.index(later), later


def _load_e2e():
    spec = importlib.util.spec_from_file_location("e2e_clean_deploy_under_test", _E2E)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_s5_skips_off_staging_without_any_aws_call(monkeypatch):
    mod = _load_e2e()
    called = []
    monkeypatch.setattr(mod, "_stack_outputs", lambda *a, **k: called.append(a) or {})
    for stage in ("test", "dev", "clean", "prod", "Staging", "staging2"):
        with pytest.raises(pytest.skip.Exception):
            mod.test_S5("ap-northeast-1", stage, "pool", "client")
    assert called == []


def test_s5_on_staging_still_fails_when_the_eval_user_stack_is_missing(monkeypatch):
    mod = _load_e2e()

    def missing(region, name):
        raise RuntimeError(f"Stack with id {name} does not exist")

    monkeypatch.setattr(mod, "_stack_outputs", missing)
    with pytest.raises(RuntimeError, match="cms-staging-eval-user"):
        mod.test_S5("us-west-2", "staging", "pool", "client")


def test_s5_skip_condition_matches_the_makefile_staging_only_deploy():
    mk = _MAKEFILE.read_text(encoding="utf-8")
    block = mk[mk.index("\ndeploy-eval-user:") + 1:]
    assert block.split("\n", 2)[1].strip() == "ifeq ($(DEPLOYMENT_STAGE),staging)", block[:200]
    assert 'if stage != "staging":' in _E2E.read_text(encoding="utf-8")


@pytest.mark.parametrize("version,ok", [((3, 10, 14), False), ((3, 11, 13), False), ((3, 12, 0), True),
                                        ((3, 14, 2), True)])
def test_the_version_floor_is_3_12(version, ok):
    """constraints.txt is the whole closure from 3.11 (pytest pulls exceptiongroup/tomli on 3.10), and from
    3.12 `python -m venv` seeds pip only (3.11 also seeds setuptools, which the closure check would reject)."""
    import types
    check = re.search(r"^version_check='([^']+)'$", _SCRIPT.read_text(encoding="utf-8"), re.M).group(1)
    fake_sys = types.SimpleNamespace(version_info=version, exit=lambda code: (_ for _ in ()).throw(SystemExit(code)))
    with pytest.raises(SystemExit) as exc:
        exec(check.replace("import sys; ", ""), {"sys": fake_sys})
    assert (exc.value.code == 0) is ok


def test_a_failed_pip_list_fails_closed_even_when_its_output_matches(tmp_path):
    """Guards pipefail: the list matches the closure exactly, but pip list itself failed."""
    proc, calls = _run(tmp_path, _repo(tmp_path), STUB_LIST_RC="1")
    assert proc.returncode != 0
    assert "pip list failed" in proc.stderr
    assert not any(" -c import " in c and "version_info" not in c for c in calls), calls


@pytest.mark.skipif(os.environ.get("LIVE_TESTS") != "1", reason="queries api.osv.dev; set LIVE_TESTS=1")
def test_no_pin_has_a_known_advisory():
    """Security review c2 W1: a lock that passes the age rule can still go stale on advisories. Run before a tag."""
    import json
    import urllib.request
    pins = {**_exact_pins(_REQS), **_exact_pins(_CONSTRAINTS)}
    body = json.dumps({"queries": [{"package": {"name": n, "ecosystem": "PyPI"}, "version": v}
                                   for n, v in sorted(pins.items())]}).encode()
    req = urllib.request.Request("https://api.osv.dev/v1/querybatch", data=body,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        results = json.load(resp)["results"]
    hits = {f"{n}=={v}": [x["id"] for x in r.get("vulns", [])]
            for (n, v), r in zip(sorted(pins.items()), results) if r.get("vulns")}
    assert not hits, hits
