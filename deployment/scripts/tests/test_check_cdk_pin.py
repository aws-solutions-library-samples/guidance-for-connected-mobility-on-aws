"""CDK pin guard (prompt 368): scripts/check_cdk_pin.py and its Makefile wiring.

A CDK deploy or diff from a venv whose aws-cdk-lib differs from requirements.txt synthesizes other templates
(2.257.0 moved the CDK provider Lambdas nodejs24.x -> nodejs22.x against stacks deployed from 2.272.0, prompt 357).

* Script: a mismatch, a missing package, a >= or absent pin each fail; equal pins pass; the shipped
  requirements.txt ==-pins every checked package.
* Makefile: a guarded goal refuses before any aws/cdk call when the check fails, on every stage; it runs when the
  check passes; CDK_PIN_ALLOW_MISMATCH=1 as a make argument (only exactly 1; not from the environment) runs with a
  warning; make -n and unguarded goals skip the
  check; a missing deployment/.venv refuses; every diff-*/synth-* target and every main-guard goal is covered.

Run: cd deployment && .venv/bin/python -m pytest scripts/tests/test_check_cdk_pin.py -q
"""
import importlib.metadata
import importlib.util
import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

_DEPLOYMENT = Path(__file__).resolve().parents[2]
_MAKEFILE = _DEPLOYMENT / "Makefile"
_SCRIPT = _DEPLOYMENT / "scripts" / "check_cdk_pin.py"
_REQUIREMENTS = _DEPLOYMENT / "requirements.txt"

_spec = importlib.util.spec_from_file_location("check_cdk_pin", _SCRIPT)
pin = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pin)

_PINNED = ("aws-cdk-lib==2.272.0\naws-cdk.aws-kinesisanalytics-flink-alpha==2.272.0a0\n"
           "constructs==10.8.1\nboto3>=1.26.0\n")
_GOOD = {"aws-cdk-lib": "2.272.0", "aws-cdk.aws-kinesisanalytics-flink-alpha": "2.272.0a0", "constructs": "10.8.1"}


def _installed(versions):
    def get(name):
        if name not in versions:
            raise importlib.metadata.PackageNotFoundError(name)
        return versions[name]
    return get


# ── Script ───────────────────────────────────────────────────────────────────

def test_equal_pins_pass():
    assert pin.check(pin.read_pins(_PINNED), _installed(_GOOD)) == []


@pytest.mark.parametrize("name,have", [
    ("aws-cdk-lib", "2.257.0"),
    ("aws-cdk-lib", "2.272.1"),
    ("aws-cdk.aws-kinesisanalytics-flink-alpha", "2.257.0a0"),
    ("constructs", "10.6.0"),
])
def test_any_mismatch_fails_and_names_both_versions(name, have):
    problems = pin.check(pin.read_pins(_PINNED), _installed(dict(_GOOD, **{name: have})))
    assert len(problems) == 1 and name in problems[0] and have in problems[0], problems


def test_package_not_installed_fails():
    versions = {k: v for k, v in _GOOD.items() if k != "constructs"}
    problems = pin.check(pin.read_pins(_PINNED), _installed(versions))
    assert len(problems) == 1 and "not installed" in problems[0]


@pytest.mark.parametrize("line", ["aws-cdk-lib>=2.272.0", "aws-cdk-lib~=2.272.0", "aws-cdk-lib", "", "aws-cdk-lib=="])
def test_cdk_package_not_exactly_pinned_fails(line):
    text = _PINNED.replace("aws-cdk-lib==2.272.0", line)
    problems = pin.check(pin.read_pins(text), _installed(_GOOD))
    assert len(problems) == 1 and "aws-cdk-lib" in problems[0] and "==" in problems[0], problems


def test_names_compare_normalized_and_comments_ignored():
    text = "AWS_CDK_LIB == 2.272.0  # the pin\naws-cdk-aws-kinesisanalytics-flink-alpha==2.272.0a0\nconstructs==10.8.1\n"
    assert pin.check(pin.read_pins(text), _installed(_GOOD)) == []


def test_shipped_requirements_pin_every_checked_package_exactly():
    pins = pin.read_pins(_REQUIREMENTS.read_text())
    for name in pin.CHECKED:
        op, ver = pins.get(pin._norm(name), ("", ""))
        assert op == "==" and ver, f"{name} is not ==-pinned in deployment/requirements.txt"


_CONSTRAINTS = _DEPLOYMENT / "constraints.txt"
_CLI_VERSION = _DEPLOYMENT / "cdk-cli-version.txt"


def _fake_cdk(folder: Path, out: str, rc: int = 0) -> Path:
    """An executable `cdk` that prints ``out`` on stdout and exits ``rc``."""
    folder.mkdir(parents=True, exist_ok=True)
    exe = folder / "cdk"
    _write_exec(exe, f"#!/bin/bash\nprintf '%s\\n' {out!r}\nexit {rc}\n")
    return exe


def _run(req: Path, *extra: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(_SCRIPT), "--requirements", str(req), *extra],
                          capture_output=True, text=True)


def test_script_end_to_end_under_this_interpreter(tmp_path):
    try:
        have = {n: importlib.metadata.version(n) for n in pin.CHECKED}
    except importlib.metadata.PackageNotFoundError:
        pytest.skip("CDK packages not installed in this interpreter")
    req = tmp_path / "requirements.txt"
    req.write_text("".join(f"{n}=={v}\n" for n, v in have.items()))
    (tmp_path / "cdk-cli-version.txt").write_text("# pin\n2.1126.0\n")
    cdk = str(_fake_cdk(tmp_path / "bin", "2.1126.0 (build a90d578)"))
    ok = _run(req, "--cdk", cdk)
    assert ok.returncode == 0, ok.stderr
    req.write_text(req.read_text().replace(have["aws-cdk-lib"], "2.0.0"))
    bad = _run(req, "--cdk", cdk)
    assert bad.returncode == 1 and "pinned 2.0.0, installed " + have["aws-cdk-lib"] in bad.stderr


# ── constraints file (prompt 370, p368 security S3) ──────────────────────────

@pytest.mark.parametrize("line", ["-c constraints.txt", "--constraint constraints.txt", "--constraint=constraints.txt",
                                  "  -c   constraints.txt  # the closure"])
def test_constraint_lines_resolve_beside_the_requirements_file(tmp_path, line):
    assert pin.constraint_files(f"boto3==1\n{line}\n", tmp_path) == [(tmp_path / "constraints.txt").resolve()]


def test_no_constraint_line_names_no_file(tmp_path):
    assert pin.constraint_files("-r other.txt\n# -c constraints.txt\nboto3==1\n", tmp_path) == []


def test_constraints_equal_pass_and_each_kind_of_drift_fails():
    pins = pin.read_pins("six==1.17.0\ntypeguard==2.13.3\n")
    good = {"six": "1.17.0", "typeguard": "2.13.3"}
    assert pin.check_constraints(pins, _installed(good), "constraints.txt") == []
    drift = pin.check_constraints(pins, _installed(dict(good, typeguard="4.4.0")), "constraints.txt")
    assert len(drift) == 1 and "typeguard" in drift[0] and "2.13.3" in drift[0] and "4.4.0" in drift[0]
    gone = pin.check_constraints(pins, _installed({"six": "1.17.0"}), "constraints.txt")
    assert len(gone) == 1 and "not installed" in gone[0]


@pytest.mark.parametrize("line", ["six>=1.17.0", "six", "six~=1.17"])
def test_constraint_not_exactly_pinned_fails(line):
    problems = pin.check_constraints(pin.read_pins(line + "\n"), _installed({"six": "1.17.0"}), "constraints.txt")
    assert len(problems) == 1 and "==" in problems[0]


def test_constraint_drift_fails_the_script(tmp_path):
    try:
        have = {n: importlib.metadata.version(n) for n in (*pin.CHECKED, "typeguard")}
    except importlib.metadata.PackageNotFoundError:
        pytest.skip("CDK packages not installed in this interpreter")
    req = tmp_path / "requirements.txt"
    req.write_text("-c constraints.txt\n" + "".join(f"{n}=={have[n]}\n" for n in pin.CHECKED))
    (tmp_path / "cdk-cli-version.txt").write_text("2.1126.0\n")
    cdk = str(_fake_cdk(tmp_path / "bin", "2.1126.0"))
    (tmp_path / "constraints.txt").write_text(f"typeguard=={have['typeguard']}\n")
    assert _run(req, "--cdk", cdk).returncode == 0
    (tmp_path / "constraints.txt").write_text("typeguard==0.0.1\n")
    bad = _run(req, "--cdk", cdk)
    assert bad.returncode == 1 and "typeguard: constrained to 0.0.1" in bad.stderr
    (tmp_path / "constraints.txt").unlink()
    gone = _run(req, "--cdk", cdk)
    assert gone.returncode == 1 and "constraints" in gone.stderr and "not found" in gone.stderr


def test_shipped_requirements_apply_the_constraints_file():
    assert pin.constraint_files(_REQUIREMENTS.read_text(), _DEPLOYMENT) == [_CONSTRAINTS.resolve()]
    pins = pin.read_pins(_CONSTRAINTS.read_text())
    assert pins and all(op == "==" and v for op, v in pins.values()), pins


def _closure(roots) -> dict[str, str]:
    """{normalized name: installed version} of ``roots`` and every runtime dependency under this interpreter."""
    from packaging.requirements import Requirement
    seen: dict[str, str] = {}
    todo = list(roots)
    while todo:
        name = todo.pop()
        key = pin._norm(name)
        if key in seen:
            continue
        dist = importlib.metadata.distribution(name)
        seen[key] = dist.version
        for raw in dist.requires or []:
            r = Requirement(raw)
            if r.marker is None or r.marker.evaluate({"extra": ""}):
                todo.append(r.name)
    return seen


def test_constraints_cover_the_cdk_packages_dependency_closure():
    """Every package the CDK pins pull in is pinned in requirements.txt or constraints.txt, at the version here."""
    try:
        closure = _closure(pin.CHECKED)
    except importlib.metadata.PackageNotFoundError:
        pytest.skip("CDK packages not installed in this interpreter")
    pytest.importorskip("packaging")
    pinned = {**pin.read_pins(_CONSTRAINTS.read_text()), **pin.read_pins(_REQUIREMENTS.read_text())}
    missing = sorted(n for n in closure if n not in pinned)
    assert not missing, f"add to deployment/constraints.txt: {[f'{n}=={closure[n]}' for n in missing]}"
    if all(pinned[pin._norm(n)][1] == importlib.metadata.version(n) for n in pin.CHECKED):
        wrong = {n: (pinned[n][1], v) for n, v in closure.items() if pinned[n][1] != v}
        assert not wrong, f"pinned vs installed: {wrong}"


# ── cdk CLI version (prompt 370, p368 security S3) ───────────────────────────

def test_cli_pin_reads_the_first_non_comment_line():
    assert pin.read_cli_pin("# why\n\n 2.1126.0  # the CLI\n2.0.0\n") == "2.1126.0"
    assert pin.read_cli_pin("# only comments\n") == ""


def test_cli_at_the_pin_passes(tmp_path):
    assert pin.check_cli("2.1126.0", str(_fake_cdk(tmp_path, "2.1126.0 (build a90d578)"))) == []


@pytest.mark.parametrize("out", ["2.1127.0 (build x)", "2.1126.1", "12.1126.0", "2.11260.0", "2.1126"])
def test_cli_at_another_version_fails(tmp_path, out):
    problems = pin.check_cli("2.1126.0", str(_fake_cdk(tmp_path, out)))
    assert len(problems) == 1 and "pinned 2.1126.0" in problems[0], problems


def test_cli_missing_failing_or_unpinned_fails(tmp_path):
    assert "not found on PATH" in pin.check_cli("2.1126.0", str(tmp_path / "no-cdk"))[0]
    assert "exited 3" in pin.check_cli("2.1126.0", str(_fake_cdk(tmp_path / "a", "2.1126.0", rc=3)))[0]
    assert "names no version" in pin.check_cli("", str(_fake_cdk(tmp_path / "b", "2.1126.0")))[0]


def test_cli_version_file_missing_fails_the_script(tmp_path):
    try:
        have = {n: importlib.metadata.version(n) for n in pin.CHECKED}
    except importlib.metadata.PackageNotFoundError:
        pytest.skip("CDK packages not installed in this interpreter")
    req = tmp_path / "requirements.txt"
    req.write_text("".join(f"{n}=={v}\n" for n, v in have.items()))
    p = _run(req, "--cdk", str(_fake_cdk(tmp_path / "bin", "2.1126.0")))
    assert p.returncode == 1 and "cdk-cli-version.txt not found" in p.stderr
    (tmp_path / "cdk-cli-version.txt").write_text("2.1126.0\n")
    other = _run(req, "--cdk", str(_fake_cdk(tmp_path / "bin2", "2.1200.0")))
    assert other.returncode == 1 and "is 2.1200.0" in other.stderr


def test_shipped_cli_pin_is_an_exact_version():
    assert re.fullmatch(r"\d+\.\d+\.\d+", pin.read_cli_pin(_CLI_VERSION.read_text()))


def test_the_makefile_runs_no_cdk_other_than_the_one_on_path():
    """The CLI check runs `cdk` from PATH; a target that ran npx cdk or another binary would escape it."""
    text = _MAKEFILE.read_text()
    assert not re.search(r"npx\s+(-y\s+|--yes\s+)?(aws-)?cdk\b", text)
    assert not re.search(r"\$\(CDK\)", text)


def test_missing_requirements_file_fails(tmp_path):
    p = subprocess.run([sys.executable, str(_SCRIPT), "--requirements", str(tmp_path / "none.txt")],
                       capture_output=True, text=True)
    assert p.returncode == 1 and "not found" in p.stderr


# ── Makefile wiring ──────────────────────────────────────────────────────────

_STUB = r"""#!/bin/bash
if [ "$(basename "$0")" = aws ] && [ "${1:-}" = configure ]; then exit 1; fi
echo "$(basename "$0") $*" >> "$CALL_LOG"
if [ "$(basename "$0")" = aws ] && [ "${1:-} ${2:-}" = "sts get-caller-identity" ]; then echo 123456789012; exit 0; fi
[ "$(basename "$0")" = cdk ] && exit 0
exit 1
"""

# Stands in for deployment/.venv/bin/python: records the check and exits with FAKE_PIN_RC.
_FAKE_PY = r"""#!/bin/bash
echo "venv-python $*" >> "$CALL_LOG"
case "$*" in *check_cdk_pin.py*) echo "fake pin check rc=${FAKE_PIN_RC:-0}" >&2; exit "${FAKE_PIN_RC:-0}";; esac
exit 0
"""

# Guarded; the recipe reaches `aws sts get-caller-identity`, then scripts/cdk_deploy_flink_checked.sh (p461): `cdk synth`,
# the Flink code check (the fake .venv/bin/python, which passes it), then `cdk deploy --app <assembly> ...`.
_TARGET = "deploy-fleetwise"


def _write_exec(path: Path, text: str) -> None:
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


class Sandbox:
    def __init__(self, root: Path):
        self.root = root
        self.bin = root / "bin"
        self.bin.mkdir()
        for name in ("aws", "cdk", "agentcore", "npx", "docker", "finch", "podman", "git"):
            _write_exec(self.bin / name, _STUB)
        self.dep = root / "repo" / "deployment"
        (self.dep / ".venv" / "bin").mkdir(parents=True)
        (self.dep / ".venv" / "bin" / "activate").write_text("# stub\n")
        _write_exec(self.dep / ".venv" / "bin" / "python", _FAKE_PY)
        shutil.copy(_MAKEFILE, self.dep / "Makefile")
        shutil.copy(_REQUIREMENTS, self.dep / "requirements.txt")
        (self.dep / "scripts").mkdir(exist_ok=True)
        shutil.copy(_DEPLOYMENT / "scripts" / "cdk_deploy_flink_checked.sh", self.dep / "scripts")
        (self.dep / "scripts" / "flink_code_check.py").write_text("# stub: the fake .venv/bin/python never runs it\n")
        self.call_log = root / "calls.log"
        self.env = {k: v for k, v in os.environ.items()
                    if not k.startswith(("CDK_PIN", "DEPLOY_", "MAKE", "FAKE_", "DEPLOYMENT_STAGE", "AWS_", "GIT_"))}
        self.env.update(PATH=f"{self.bin}{os.pathsep}{os.environ.get('PATH', '')}", HOME=str(root),
                        CALL_LOG=str(self.call_log))

    def make(self, *args: str, stage: str = "dev", **env: str) -> subprocess.CompletedProcess:
        if self.call_log.exists():
            self.call_log.unlink()
        argv = ["make", "--no-print-directory", *args, "AWS_PROFILE=default", "AWS_REGION=us-west-2",
                f"DEPLOYMENT_STAGE={stage}"]
        return subprocess.run(argv, cwd=self.dep, env=dict(self.env, **env), capture_output=True, text=True,
                              timeout=120)

    def calls(self) -> list[str]:
        return self.call_log.read_text().splitlines() if self.call_log.exists() else []

    def checked(self) -> bool:
        return any("check_cdk_pin.py" in c for c in self.calls())

    def deploy_ran(self) -> bool:
        """The wrapper's final `cdk deploy --app <assembly> cms-<stage>-fleetwise` ran."""
        return any(re.match(r"cdk deploy --app \S+ cms-\w+-fleetwise(\s|$)", c) for c in self.calls())

    def deployed(self) -> bool:
        return any(c.startswith(("cdk ", "aws sts")) for c in self.calls())


needs_make = pytest.mark.skipif(shutil.which("make") is None, reason="make required")


@pytest.fixture
def sb(tmp_path):
    return Sandbox(tmp_path)


@needs_make
@pytest.mark.parametrize("stage", ["dev", "staging", "prod"])
def test_mismatch_refuses_before_any_call_on_every_stage(sb, stage):
    p = sb.make(_TARGET, stage=stage, FAKE_PIN_RC="1")
    assert p.returncode != 0
    assert "CDK pin guard refused" in p.stderr
    assert sb.checked() and not sb.deployed(), sb.calls()


@needs_make
def test_match_runs(sb):
    p = sb.make(_TARGET, FAKE_PIN_RC="0")
    assert "CDK pin guard refused" not in p.stderr
    assert sb.checked() and sb.deploy_ran(), (p.stderr, sb.calls())


@needs_make
def test_check_runs_with_the_deployment_venv_and_requirements(sb):
    sb.make(_TARGET, FAKE_PIN_RC="0")
    line = next(c for c in sb.calls() if "check_cdk_pin.py" in c)
    assert f"{sb.dep}/scripts/check_cdk_pin.py" in line.replace("//", "/")
    assert f"--requirements {sb.dep}/requirements.txt" in line.replace("//", "/")


@needs_make
def test_override_1_runs_with_warning(sb):
    p = sb.make(_TARGET, "CDK_PIN_ALLOW_MISMATCH=1", FAKE_PIN_RC="1")
    assert "CDK_PIN_ALLOW_MISMATCH=1" in p.stderr and "CDK pin guard refused" not in p.stderr
    assert sb.deploy_ran(), (p.stderr, sb.calls())


@needs_make
@pytest.mark.parametrize("value", ["0", "yes", "true", "11"])
def test_override_other_values_refuse(sb, value):
    p = sb.make(_TARGET, f"CDK_PIN_ALLOW_MISMATCH={value}", FAKE_PIN_RC="1")
    assert "CDK pin guard refused" in p.stderr and not sb.deployed()


@needs_make
def test_override_from_the_environment_is_ignored(sb):
    # An export left in a shell must not turn the guard into a warning for every later deploy (security c1 S1).
    p = sb.make(_TARGET, FAKE_PIN_RC="1", CDK_PIN_ALLOW_MISMATCH="1")
    assert "CDK pin guard refused" in p.stderr and not sb.deployed()


@needs_make
def test_override_reaches_a_sub_make(sb):
    # destroy-fwe-lake checks at its child $(MAKE) _fwe-lake; a command-line override must reach it.
    p = sb.make("destroy-fwe-lake", "CDK_PIN_ALLOW_MISMATCH=1", FAKE_PIN_RC="1")
    assert "CDK pin guard refused" not in p.stderr and "CDK_PIN_ALLOW_MISMATCH=1" in p.stderr


@needs_make
def test_guard_variables_cannot_be_set_from_outside(sb):
    p = sb.make(_TARGET, "CDK_PIN_GUARD_RC=0", "CDK_PIN_GUARD_HIT=", FAKE_PIN_RC="1")
    assert "CDK pin guard refused" in p.stderr and not sb.deployed()


@needs_make
def test_missing_venv_refuses(sb):
    (sb.dep / ".venv" / "bin" / "python").unlink()
    p = sb.make(_TARGET)
    assert "deployment/.venv/bin/python missing" in p.stderr and "CDK pin guard refused" in p.stderr
    assert not sb.deployed()


@needs_make
def test_dry_run_skips_the_check(sb):
    sb.make("-n", _TARGET, FAKE_PIN_RC="1")
    assert not sb.checked()


@needs_make
def test_unguarded_goal_is_not_checked(sb):
    sb.make("help", FAKE_PIN_RC="1")
    assert not sb.checked()


@needs_make
@pytest.mark.parametrize("goal", ["diff-ota", "diff-fwe-lake", "staging-deploy", "deploy-all",
                                  "_fwe-lake", "prod-deploy", "clean-deploy-test", "destroy-fwe-lake"])
def test_diff_and_chained_deploy_goals_are_checked(sb, goal):
    p = sb.make(goal, FAKE_PIN_RC="1")
    assert "CDK pin guard refused" in p.stderr and not sb.deployed()
    # The pin check is the first and only call: prod-deploy refuses before its prompt, clean-deploy-test before
    # its early phases (review c1 S2, c2 W2).
    assert [c for c in sb.calls() if not c.startswith("aws configure")] == \
        [next(c for c in sb.calls() if "check_cdk_pin.py" in c)], sb.calls()


def _make_value(sb: Sandbox, var: str) -> list[str]:
    extra = sb.root / "eval.mk"
    extra.write_text(f"$(info VALUE=[$({var})])\neval-noop:\n\t@true\n")
    p = subprocess.run(["make", "--no-print-directory", "-f", "Makefile", "-f", str(extra), "eval-noop",
                        "AWS_PROFILE=default", "AWS_REGION=us-west-2"], cwd=sb.dep, env=sb.env,
                       capture_output=True, text=True, timeout=60, check=True)
    m = re.search(r"^VALUE=\[(.*)\]$", p.stdout, re.M)
    assert m, p.stdout
    return m.group(1).split()


@needs_make
def test_every_diff_and_synth_target_is_covered(sb):
    targets = set(re.findall(r"^((?:diff|synth)-[A-Za-z0-9_-]+):", _MAKEFILE.read_text(), re.M))
    covered = set(_make_value(sb, "CDK_PIN_GUARD_EXTRA_GOALS"))
    assert targets, "no diff-*/synth-* targets found"
    assert targets <= covered, f"not in CDK_PIN_GUARD_EXTRA_GOALS: {sorted(targets - covered)}"


@needs_make
def test_hit_list_includes_both_main_guard_lists():
    text = _MAKEFILE.read_text()
    block = text[text.index("override CDK_PIN_GUARD_HIT"):]
    block = block[:block.index("\n\n")]
    for var in ("DEPLOY_MAIN_GUARD_GOALS", "DEPLOY_MAIN_GUARD_ALWAYS_GOALS", "CDK_PIN_GUARD_EXTRA_GOALS"):
        assert f"$({var})" in block, var


def _recipe(target: str) -> tuple[str, list[str]]:
    """(prerequisite text, recipe lines without comments, quoted strings blanked) of a Makefile target."""
    lines = _MAKEFILE.read_text().splitlines()
    i = next(n for n, l in enumerate(lines) if re.match(rf"^{re.escape(target)}:", l))
    prereqs = lines[i].split(":", 1)[1].split("##", 1)[0].strip()
    body = []
    for l in lines[i + 1:]:
        if l and not l.startswith("\t"):
            break
        if not re.match(r"^\t@?#", l):
            # An echo/printf message is not a command (configure-flink's echo names `cdk deploy`): blank only those
            # quoted arguments, so `@echo "x"; cdk deploy` and `sh -c "cdk deploy"` still show (review c2 S1, c3 S1).
            body.append(re.sub(r'\b(echo|printf)\s+("(?:[^"\\]|\\.)*"|\'[^\']*\')', r'\1 ""', l))
    return prereqs, body


@needs_make
def test_no_cdk_goals_really_run_no_cdk(sb):
    goals = _make_value(sb, "CDK_PIN_GUARD_NO_CDK_GOALS")
    assert goals
    for g in goals:
        prereqs, body = _recipe(g)
        assert prereqs == "", f"{g} has prerequisites {prereqs!r}; a prerequisite can reach cdk"
        text = "\n".join(body)
        # cdk_deploy_flink_checked.sh: `cdk synth` + `cdk deploy` behind a wrapper (p461; review p477 c1 S1).
        for token in ("cdk deploy", "cdk diff", "cdk synth", "$(MAKE)", "npx cdk", "deploy_connector",
                      "cdk_deploy_flink_checked.sh"):
            assert token not in text, f"{g} runs {token!r}: remove it from CDK_PIN_GUARD_NO_CDK_GOALS"


@needs_make
def test_no_cdk_goal_is_not_checked(sb):
    sb.make("sync-manifests", FAKE_PIN_RC="1")
    assert not sb.checked()


def test_readme_installs_the_pinned_cli():
    readme = (_DEPLOYMENT.parent / "README.md").read_text()
    installs = re.findall(r"npm install -g aws-cdk(\S*)", readme)
    assert installs and all(i == "@" + pin.read_cli_pin(_CLI_VERSION.read_text()) for i in installs), installs


def test_cli_check_follows_cdk_real_bin_as_the_shim_does(tmp_path, monkeypatch):
    """deployment/scripts/cdk runs $CDK_REAL_BIN when set; the check must look at that binary (security c1)."""
    monkeypatch.setenv("PATH", f"{_fake_cdk(tmp_path / 'path', '2.1126.0').parent}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("CDK_REAL_BIN", str(_fake_cdk(tmp_path / "real", "2.1200.0")))
    problems = pin.check_cli("2.1126.0", "cdk")
    assert len(problems) == 1 and "is 2.1200.0" in problems[0], problems
    monkeypatch.delenv("CDK_REAL_BIN")
    assert pin.check_cli("2.1126.0", "cdk") == []


def test_the_shim_still_honours_cdk_real_bin():
    """If the shim stops reading CDK_REAL_BIN, the check above checks the wrong thing; keep them in step."""
    assert "CDK_REAL_BIN" in (_DEPLOYMENT / "scripts" / "cdk").read_text()
