# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Shape of .gitlab-ci.yml that GitLab checks before it runs any job.

1. Every ``script`` / ``before_script`` / ``after_script`` entry is a string. An unquoted
   ``- echo "── pre-commit hook: public clone ──"`` is a YAML mapping (colon-space), GitLab rejects the
   whole file ("yaml invalid", 0 jobs) and no job runs, so no CI job can report it
   (issues/2026-12-18-gitlab-ci-yaml-invalid/: every CMS pipeline from 12-16 to 12-18).
2. ``workflow: rules`` starts pipelines only for main, tags and merge requests (prompt 434), and a
   ``vX.Y.Z`` tag pipeline still offers ``publish_to_github``.
3. ``publish_to_github`` is in the ``github-mirror`` environment (the Environment scope of ``GITHUB_TOKEN``), no
   ``rules:`` entry reads ``GITHUB_TOKEN`` (GitLab may not define environment-scoped variables when it evaluates
   rules, so such a rule would hide the job on every tag), its script fails on an empty token and probes the GitHub
   API with it, and no other job declares that environment or names the token (prompt 462).
4. ``cms-ui-vitest`` runs as 8 shards of 1 worker (prompt 473; 6 before), each one shard of the suite, and the node:test scripts run once; both CMS UI
   vitest jobs pass ``--pool=forks`` (the config's threads pool hangs on Linux) (prompt 462).
5. The CMS UI bundle hygiene test runs in exactly one job: ``cms-ui-vitest`` excludes it iff
   ``cms-ui-bundle-hygiene`` runs it (and only it), and the two jobs share image, install and ``rules``
   (issues/2026-12-21-cms-ui-vitest-bundle-build-oom/).

6. The npm and pip test jobs run on tag pipelines too, and making any job that runs there declare ``github-mirror``
   fails check 3; ``publish_to_github`` installs only hash-locked wheels from ``ci/publish-requirements.txt``, with the
   token unset for pip (prompt 473; replaces test_gitlab_ci_tag_rules.py, which kept those jobs off tags).

``.gitlab-ci.yml`` is publish-excluded, so the tests skip on a mirror-shaped tree.

MUTANTS (caught): the colon echo line unquoted again (test_a_colon_echo_line_is_caught); the workflow
block removed or its tag rule dropped (test_workflow_*); the hygiene file's ``--exclude`` dropped, the new
job's file argument dropped, one job's ``rules`` changed (test_bundle_hygiene_mutants_are_caught, and run
against the real file); the ``$GITHUB_TOKEN == null`` rule restored, the environment dropped or renamed, the empty
check or the API probe dropped, another job reading the token or declaring the environment
(test_publish_token_mutants_are_caught); the shard flag,
``parallel``, the first-shard guard, ``--maxWorkers=1`` or either job's ``--pool=forks`` dropped (test_vitest_shard_mutants_are_caught). Dropping the final ``when: never`` is an equivalent
mutant (GitLab starts no pipeline when no workflow rule matches); it stays for the reader.
"""
from __future__ import annotations

import copy
import re
import shlex
from pathlib import Path

import pytest

yaml = pytest.importorskip("yaml")

_CI = Path(__file__).resolve().parents[2] / ".gitlab-ci.yml"
_SCRIPT_KEYS = ("before_script", "script", "after_script")
_QUOTED = """    - 'echo "── pre-commit hook: public clone vs maintainer clone ──"'\n"""
_UNQUOTED = """    - echo "── pre-commit hook: public clone vs maintainer clone ──"\n"""

pytestmark = pytest.mark.skipif(not _CI.is_file(), reason=".gitlab-ci.yml is not shipped to the public mirror")


def _non_string_script_entries(doc: dict) -> list[str]:
    """``job.key[i]`` for every script entry GitLab would reject (not a string or a list of strings)."""
    bad = []
    for name, job in doc.items():
        if not isinstance(job, dict):
            continue
        for key in _SCRIPT_KEYS:
            if key not in job:
                continue
            val = job[key]
            if isinstance(val, str):
                continue
            if not isinstance(val, list):
                bad.append(f"{name}.{key}")
                continue
            for i, entry in enumerate(val):
                ok = isinstance(entry, str) or (
                    isinstance(entry, list) and all(isinstance(e, str) for e in entry))
                if not ok:
                    bad.append(f"{name}.{key}[{i}] = {entry!r}")
    return bad


def _doc() -> dict:
    return yaml.safe_load(_CI.read_text())


def test_every_script_entry_is_a_string():
    assert _non_string_script_entries(_doc()) == []


def test_a_colon_echo_line_is_caught():
    """Mutant: the 12-16 line, unquoted again, must be flagged."""
    text = _CI.read_text()
    assert text.count(_QUOTED) == 1, "the quoted drift-guards echo line moved; update this mutant"
    bad = _non_string_script_entries(yaml.safe_load(text.replace(_QUOTED, _UNQUOTED)))
    assert len(bad) == 1 and bad[0].startswith("drift-guards.script["), bad


def _workflow_starts(rules: list[dict], env: dict[str, str]) -> bool:
    """Evaluate the workflow rules for one push, for the three expression forms the block uses."""
    for rule in rules:
        cond = rule.get("if")
        if cond is None:
            hit = True
        elif cond == "$CI_COMMIT_TAG":
            hit = bool(env.get("CI_COMMIT_TAG"))
        elif cond == '$CI_PIPELINE_SOURCE == "merge_request_event"':
            hit = env.get("CI_PIPELINE_SOURCE") == "merge_request_event"
        elif cond == "$CI_COMMIT_BRANCH == $CI_DEFAULT_BRANCH":
            hit = bool(env.get("CI_COMMIT_BRANCH")) and env.get("CI_COMMIT_BRANCH") == env["CI_DEFAULT_BRANCH"]
        else:
            raise AssertionError(f"unmodelled workflow condition {cond!r}; extend this evaluator")
        if hit:
            return rule.get("when", "always") != "never"
    return False  # GitLab: no rule matched -> no pipeline


_PUSHES = {
    "main push": ({"CI_PIPELINE_SOURCE": "push", "CI_COMMIT_BRANCH": "main"}, True),
    "main schedule": ({"CI_PIPELINE_SOURCE": "schedule", "CI_COMMIT_BRANCH": "main"}, True),
    "release tag": ({"CI_PIPELINE_SOURCE": "push", "CI_COMMIT_TAG": "v0.6.0"}, True),
    "merge request": ({"CI_PIPELINE_SOURCE": "merge_request_event"}, True),
    "wip branch push": ({"CI_PIPELINE_SOURCE": "push", "CI_COMMIT_BRANCH": "wip/p434-x"}, False),
    "records branch push": ({"CI_PIPELINE_SOURCE": "push", "CI_COMMIT_BRANCH": "records/p434"}, False),
    "fix branch push": ({"CI_PIPELINE_SOURCE": "push", "CI_COMMIT_BRANCH": "fix/x"}, False),
}


@pytest.mark.parametrize("case", sorted(_PUSHES))
def test_workflow_rules_start_pipelines_only_for_main_tags_and_mrs(case):
    env, expected = _PUSHES[case]
    rules = (_doc().get("workflow") or {}).get("rules")
    assert rules, "workflow: rules is missing, so every branch push runs a pipeline again"
    assert _workflow_starts(rules, {"CI_DEFAULT_BRANCH": "main", **env}) is expected


def test_release_tag_pipeline_still_offers_publish_to_github():
    rules = _doc()["publish_to_github"]["rules"]
    assert {"if": r"$CI_COMMIT_TAG =~ /^v\d+\.\d+\.\d+$/", "when": "manual"} in rules
    assert _doc()["publish_to_github"]["stage"] == "sync"


_ENV = "github-mirror"
_PUBLISH = "publish_to_github"


def _publish_token_problems(doc: dict) -> list[str]:
    """Every way the GITHUB_TOKEN-to-one-environment shape is broken in ``doc``."""
    problems = []
    job = doc.get(_PUBLISH) or {}
    env = job.get("environment")
    name = env.get("name") if isinstance(env, dict) else env
    # The check reads this file only: an include or a child pipeline could declare the environment unseen.
    if "include" in doc:
        problems.append("top-level include: is not resolved by this check; teach it, or keep CI in one file")
    for other, body in doc.items():
        if isinstance(body, dict) and "trigger" in body:
            problems.append(f"job {other} triggers a child pipeline, which this check can't see into")
    if name != _ENV:
        problems.append(f"{_PUBLISH} environment is {env!r}, want name {_ENV!r}")
    if "GITHUB_TOKEN" in str(job.get("rules")):
        problems.append(f"{_PUBLISH} rules read GITHUB_TOKEN: {job.get('rules')!r}")
    steps = "\n".join(str(e) for e in [*(job.get("before_script") or []), *(job.get("script") or [])])
    if '[ -z "${GITHUB_TOKEN:-}" ]' not in steps:
        problems.append(f"{_PUBLISH} has no empty-token check")
    if "api.github.com/repos/aws-solutions-library-samples/" not in steps or '"Authorization": "Bearer "' not in steps:
        problems.append(f"{_PUBLISH} has no GitHub API probe that sends the token")
    for other, body in doc.items():
        # The scope is what hands a job the token: any job in this environment gets it in its process env, where an
        # install script reads it without the YAML naming it. A name with a variable could expand to it.
        other_env = body.get("environment") if isinstance(body, dict) and other != _PUBLISH else None
        other_name = other_env.get("name") if isinstance(other_env, dict) else other_env
        if other_name is not None and (str(other_name) == _ENV or "$" in str(other_name)):
            problems.append(f"job {other} declares environment {other_name!r}, so it would receive GITHUB_TOKEN")
        if isinstance(body, dict) and other != _PUBLISH and _PUBLISH in str(body.get("extends", "")):
            problems.append(f"job {other} extends {_PUBLISH}, so it inherits its environment")
        if other != _PUBLISH and isinstance(body, dict) and re.search(r"(?<![A-Za-z0-9_])GITHUB_TOKEN(?![A-Za-z0-9_])", str(
                {k: v for k, v in body.items() if k in ("before_script", "script", "after_script", "variables", "rules")})):
            problems.append(f"job {other} reads GITHUB_TOKEN")
    return problems


def test_publish_token_is_scoped_to_one_environment():
    assert _publish_token_problems(_doc()) == []


def _restore_null_rule(doc):
    doc[_PUBLISH]["rules"].insert(0, {"if": "$GITHUB_TOKEN == null", "when": "never"})


def _drop_environment(doc):
    del doc[_PUBLISH]["environment"]


def _rename_environment(doc):
    doc[_PUBLISH]["environment"] = {"name": "production"}


def _drop_empty_check(doc):
    doc[_PUBLISH]["before_script"] = [e for e in doc[_PUBLISH]["before_script"] if "-z \"${GITHUB_TOKEN" not in str(e)]


def _drop_api_probe(doc):
    doc[_PUBLISH]["before_script"] = [e for e in doc[_PUBLISH]["before_script"] if "api.github.com" not in str(e)]


def _add_include(doc):
    doc["include"] = [{"local": "ci/extra.yml"}]


def _add_trigger(doc):
    doc["child"] = {"trigger": {"include": "ci/child.yml"}}


def _other_job_extends_publish(doc):
    doc["copy_of_publish"] = {"extends": _PUBLISH, "script": ["true"]}


def _other_job_in_environment(doc):
    doc["cms-ui-vitest"]["environment"] = {"name": _ENV}


def _other_job_reads_token(doc):
    doc["cms-ui-vitest"]["script"] = [*doc["cms-ui-vitest"]["script"], 'echo "${GITHUB_TOKEN:+set}"']


@pytest.mark.parametrize("mutate", [_restore_null_rule, _drop_environment, _rename_environment, _drop_empty_check,
                                    _drop_api_probe, _other_job_reads_token, _other_job_in_environment,
                                    _other_job_extends_publish, _add_include, _add_trigger],
                         ids=lambda f: f.__name__)
def test_publish_token_mutants_are_caught(mutate):
    doc = _doc()
    mutated = copy.deepcopy(doc)
    mutate(mutated)
    assert mutated != doc, "mutant changed nothing; the job text moved, update the mutant"
    assert _publish_token_problems(mutated) != []


_SHARD = '--shard="$CI_NODE_INDEX/$CI_NODE_TOTAL"'


def _vitest_shard_problems(doc: dict) -> list[str]:
    job = doc.get("cms-ui-vitest") or {}
    problems = []
    if job.get("parallel") != 8:
        problems.append(f"parallel is {job.get('parallel')!r}, want 8")
    script = [str(e) for e in job.get("script") or []]
    runs = [e for e in script if e.lstrip().startswith("npx vitest run")]
    if len(runs) != 1 or _SHARD not in runs[0]:
        problems.append(f"the vitest run lacks {_SHARD}: {runs!r}")
    elif "--maxWorkers=1" not in shlex.split(runs[0]):
        problems.append(f"the vitest run must pass --maxWorkers=1 (fixed waits on a slow runner): {runs!r}")
    for name in ("cms-ui-vitest", "cms-ui-bundle-hygiene"):
        line = [e for e in (doc.get(name) or {}).get("script") or [] if str(e).lstrip().startswith("npx vitest run")]
        if len(line) != 1 or "--pool=forks" not in shlex.split(line[0]):
            problems.append(f"{name}: the vitest run must pass --pool=forks (threads hang on Linux): {line!r}")
    scripts = [e for e in script if "yarn test:scripts" in e]
    if scripts != ['if [ "$CI_NODE_INDEX" = "1" ]; then yarn test:scripts; fi']:
        problems.append(f"yarn test:scripts must run once, in the first shard: {scripts!r}")
    return problems


def test_vitest_runs_as_eight_one_worker_shards():
    assert _vitest_shard_problems(_doc()) == []


def _drop_shard(doc):
    doc["cms-ui-vitest"]["script"] = [e.replace(f" {_SHARD}", "") for e in doc["cms-ui-vitest"]["script"]]


def _drop_forks(doc):
    doc["cms-ui-vitest"]["script"] = [e.replace(" --pool=forks", "") for e in doc["cms-ui-vitest"]["script"]]


def _drop_forks_hygiene(doc):
    doc["cms-ui-bundle-hygiene"]["script"] = [e.replace(" --pool=forks", "") for e in doc["cms-ui-bundle-hygiene"]["script"]]


def _more_workers(doc):
    doc["cms-ui-vitest"]["script"] = [e.replace("--maxWorkers=1", '--maxWorkers="$VITEST_WORKERS"')
                                      for e in doc["cms-ui-vitest"]["script"]]


def _drop_parallel(doc):
    del doc["cms-ui-vitest"]["parallel"]


def _unguard_scripts(doc):
    doc["cms-ui-vitest"]["script"] = ["yarn test:scripts" if "test:scripts" in e else e
                                      for e in doc["cms-ui-vitest"]["script"]]


@pytest.mark.parametrize("mutate", [_drop_shard, _drop_parallel, _unguard_scripts, _drop_forks, _drop_forks_hygiene,
                                    _more_workers],
                         ids=lambda f: f.__name__)
def test_vitest_shard_mutants_are_caught(mutate):
    doc = _doc()
    mutated = copy.deepcopy(doc)
    mutate(mutated)
    assert mutated != doc, "mutant changed nothing; the job text moved, update the mutant"
    assert _vitest_shard_problems(mutated) != []


_HYGIENE_FILE = "src/__tests__/connectedServicesBundleHygiene.test.ts"
_VITEST_JOB = "cms-ui-vitest"
_HYGIENE_JOB = "cms-ui-bundle-hygiene"


def _vitest_run(job: dict) -> tuple[list[str], list[str]]:
    """(``--exclude`` values, positional file arguments) of the job's single ``npx vitest run`` line."""
    lines = [e for e in job.get("script", []) if isinstance(e, str) and e.lstrip().startswith("npx vitest run")]
    assert len(lines) == 1, f"expected one `npx vitest run` line, got {lines!r}"
    tokens = shlex.split(lines[0])[3:]
    excludes, files = [], []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok == "--exclude":
            excludes.append(tokens[i + 1])
            i += 2
            continue
        if tok.startswith("--exclude="):
            excludes.append(tok.split("=", 1)[1])
        elif not tok.startswith("-"):
            files.append(tok)
        i += 1
    return excludes, files


def _bundle_hygiene_problems(doc: dict) -> list[str]:
    """Every way the cms-ui-vitest / cms-ui-bundle-hygiene pairing is broken in ``doc``."""
    problems = []
    vitest, hygiene = doc.get(_VITEST_JOB), doc.get(_HYGIENE_JOB)
    if not isinstance(vitest, dict) or not isinstance(hygiene, dict):
        return [f"missing job: {_VITEST_JOB} or {_HYGIENE_JOB}"]
    excluded = _HYGIENE_FILE in _vitest_run(vitest)[0]
    v_files = _vitest_run(vitest)[1]
    h_excludes, h_files = _vitest_run(hygiene)
    runs = h_files == [_HYGIENE_FILE] and not h_excludes
    if not (excluded and runs):
        problems.append(f"pairing: excluded from {_VITEST_JOB}={excluded}, {_HYGIENE_JOB} runs only it={runs}"
                        f" (files {h_files!r})")
    if v_files:
        problems.append(f"{_VITEST_JOB} must run the whole suite, got file arguments {v_files!r}")
    for key in ("stage", "image", "before_script", "rules", "allow_failure"):
        if vitest.get(key) != hygiene.get(key):
            problems.append(f"{key} differs: {vitest.get(key)!r} vs {hygiene.get(key)!r}")
    if hygiene.get("allow_failure") is not False:
        problems.append(f"{_HYGIENE_JOB} must be blocking")
    if hygiene.get("stage") != "verify":
        problems.append(f"{_HYGIENE_JOB} stage is {hygiene.get('stage')!r}")
    if "--max-old-space-size=4096" not in str((hygiene.get("variables") or {}).get("NODE_OPTIONS", "")):
        problems.append(f"{_HYGIENE_JOB} variables.NODE_OPTIONS lacks --max-old-space-size=4096")
    return problems


def test_bundle_hygiene_test_runs_in_exactly_one_job():
    assert _bundle_hygiene_problems(_doc()) == []


def _drop_exclude(doc):
    job = doc[_VITEST_JOB]
    job["script"] = [e.replace(f"--exclude {_HYGIENE_FILE} ", "") for e in job["script"]]


def _drop_file_arg(doc):
    job = doc[_HYGIENE_JOB]
    job["script"] = [e.replace(f" {_HYGIENE_FILE}", "") for e in job["script"]]


def _change_rules(doc):
    doc[_HYGIENE_JOB]["rules"] = doc[_HYGIENE_JOB]["rules"][1:]


@pytest.mark.parametrize("mutate", [_drop_exclude, _drop_file_arg, _change_rules], ids=lambda f: f.__name__)
def test_bundle_hygiene_mutants_are_caught(mutate):
    doc = _doc()
    mutated = copy.deepcopy(doc)
    mutate(mutated)
    assert mutated != doc, "mutant changed nothing; the job text moved, update the mutant"
    assert _bundle_hygiene_problems(mutated) != []


# Names the prompt-473 block below shares with the ADP and AVX copies of this test.
_TOKEN_CI, _TOKEN_ENV, _PUBLISH_JOB, _ROOT = _CI, _ENV, _PUBLISH, _CI.parent
_token_doc = _doc
# The npm and pip test jobs that skipped tag pipelines until GITHUB_TOKEN was scoped (prompt 473); they run there now.
_MUST_RUN_ON_TAGS = ("frontend-typecheck-ratchet", "cs-portal-vitest", "cms-ui-vitest", "cms-ui-bundle-hygiene",
                     "deployment-scripts-tests", "data-processing-tests")


# --- Tag pipelines and publish_to_github's install (CMS prompt 473) ----------------------------------------------
# With GITHUB_TOKEN scoped to github-mirror (verified 2026-12-21), the pip/npm jobs run on tag pipelines (CMS and
# ADP turned them back on in prompt 473; AVX always ran them there). What keeps the token out of them is that no job
# but publish_to_github declares that environment. So every job that runs on a tag pipeline is mutated in turn to
# declare it, and the check above must catch each one. publish_to_github itself installs only hash-locked wheels, with
# the token unset for pip, from ci/publish-requirements.txt.
# MUTANTS (caught): each tag-pipeline job declaring github-mirror (test_every_tag_job_declaring_the_mirror_env_is_caught);
# a tag-skip rule added to a must-run job; --require-hashes, --only-binary, --no-deps or `env -u GITHUB_TOKEN`
# dropped; a second, unlocked pip install; a lock entry unpinned, without a hash, or with a short hash; an empty lock;
# a script key under `default:` or at top level, or `default: hooks:` (each would run inside publish_to_github
# unless the job overrides it); the job's image by tag only; apt run with the token; the after_script that drops the
# token-bearing remote.

_LOCK = _ROOT / "ci" / "publish-requirements.txt"
_PIP_LINE = ("env -u GITHUB_TOKEN pip install --quiet --no-input --require-hashes --only-binary :all: --no-deps"
             " -r ci/publish-requirements.txt")
_APT_LINE = "env -u GITHUB_TOKEN sh -c 'apt-get update -qq && apt-get install -y -qq git'"
_AFTER_LINE = "git remote remove github 2>/dev/null || true"
_NON_JOBS = {"stages", "workflow", "variables", "default", "include", "image", "services", "cache", "before_script",
             "after_script"}


def _job_map(doc: dict) -> dict:
    return {n: b for n, b in doc.items() if n not in _NON_JOBS and not n.startswith(".") and isinstance(b, dict)}


def _runs_on_tag(job: dict) -> bool:
    """Whether a vX.Y.Z tag push runs ``job``: GitLab takes the first matching rule; ``changes:`` is true on a new tag."""
    rules = job.get("rules")
    if rules is None:
        return True
    for rule in rules:
        cond = (rule.get("if") or "").strip()
        if not cond:
            hit = True
        elif cond == "$CI_COMMIT_TAG" or cond.startswith("$CI_COMMIT_TAG =~"):
            hit = True
        elif cond in ("$CI_COMMIT_BRANCH == $CI_DEFAULT_BRANCH", '$CI_PIPELINE_SOURCE == "merge_request_event"'):
            hit = False
        else:
            raise AssertionError(f"unmodelled rule condition {cond!r}; extend _runs_on_tag")
        if hit:
            return rule.get("when", "on_success") != "never"
    return False


def _tag_jobs(doc: dict) -> list:
    return sorted(n for n, b in _job_map(doc).items() if n != _PUBLISH_JOB and _runs_on_tag(b))


@pytest.mark.skipif(not _TOKEN_CI.is_file(), reason=".gitlab-ci.yml is not shipped to the public mirror")
def test_npm_and_pip_jobs_run_on_tag_pipelines():
    doc = _token_doc()
    missing = [j for j in _MUST_RUN_ON_TAGS if j not in _tag_jobs(doc)]
    assert missing == [], f"these jobs skip tag pipelines again: {missing}"
    mutated = copy.deepcopy(doc)
    mutated[_MUST_RUN_ON_TAGS[0]]["rules"].insert(0, {"if": "$CI_COMMIT_TAG", "when": "never"})
    assert _MUST_RUN_ON_TAGS[0] not in _tag_jobs(mutated)


@pytest.mark.skipif(not _TOKEN_CI.is_file(), reason=".gitlab-ci.yml is not shipped to the public mirror")
def test_every_tag_job_declaring_the_mirror_env_is_caught():
    doc = _token_doc()
    tag_jobs = _tag_jobs(doc)
    assert set(_MUST_RUN_ON_TAGS) <= set(tag_jobs)
    uncaught = []
    for name in tag_jobs:
        mutated = copy.deepcopy(doc)
        mutated[name]["environment"] = {"name": _TOKEN_ENV}
        if not any(name in p for p in _publish_token_problems(mutated)):
            uncaught.append(name)
    assert uncaught == [], f"a job declaring {_TOKEN_ENV} passed the token check: {uncaught}"


def _lock_entries(text: str) -> list:
    """Each requirement of a pip requirements file as one string (backslash continuations joined)."""
    joined = re.sub(r"\\\n", " ", text)
    return [ln.strip() for ln in joined.splitlines() if ln.strip() and not ln.lstrip().startswith("#")]


def _publish_install_problems(doc: dict, lock_text: str) -> list:
    problems = []
    job = doc.get(_PUBLISH_JOB) or {}
    steps = [str(e) for k in ("before_script", "script", "after_script") for e in job.get(k) or []]
    installs = [s for s in steps if re.search(r"\bpip3?\b[^\n]*\binstall\b", s)]
    default = doc.get("default") if isinstance(doc.get("default"), dict) else {}
    inherited = [f"default.{k}" for k in ("before_script", "script", "after_script", "hooks") if k in default]
    inherited += [k for k in ("before_script", "after_script") if k in doc]
    if inherited:
        problems.append(f"top-level default: sets {inherited}; this check doesn't model inherited steps, keep them per job")
    if not re.search(r"@sha256:[0-9a-f]{64}$", str(job.get("image", ""))):
        problems.append(f"{_PUBLISH_JOB} image must be pinned by digest: {job.get('image')!r}")
    apt = [s for s in steps if re.search(r"\b(apt|apt-get|dpkg)\b", s)]
    if apt != [_APT_LINE]:
        problems.append(f"{_PUBLISH_JOB} must run apt only as {_APT_LINE!r}, got {apt!r}")
    if [str(e) for e in job.get("after_script") or []] != [_AFTER_LINE]:
        problems.append(f"{_PUBLISH_JOB} after_script must be exactly [{_AFTER_LINE!r}]: {job.get('after_script')!r}")
    if installs != [_PIP_LINE]:
        problems.append(f"{_PUBLISH_JOB} must install only with {_PIP_LINE!r}, got {installs!r}")
    entries = _lock_entries(lock_text)
    if not entries:
        problems.append("ci/publish-requirements.txt lists no packages")
    for entry in entries:
        name, *opts = entry.split()
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*==[A-Za-z0-9.+!-]+", name):
            problems.append(f"lock entry is not one exact pin: {name!r}")
        hashes = [o for o in opts if re.fullmatch(r"--hash=sha256:[0-9a-f]{64}", o)]
        if not hashes or len(hashes) != len(opts):
            problems.append(f"lock entry {name!r} needs only --hash=sha256:<64 hex> options, got {opts!r}")
    return problems


@pytest.mark.skipif(not _TOKEN_CI.is_file(), reason=".gitlab-ci.yml is not shipped to the public mirror")
def test_publish_installs_only_hash_locked_wheels():
    assert _publish_install_problems(_token_doc(), _LOCK.read_text()) == []


def _swap_install(old, new):
    def mutate(doc, lock):
        job = doc[_PUBLISH_JOB]
        job["before_script"] = [e.replace(old, new) if e == _PIP_LINE else e for e in job["before_script"]]
        return doc, lock
    mutate.__name__ = "drop_" + old.strip().split()[0].lstrip("-").replace(" ", "_")
    return mutate


def _second_install(doc, lock):
    doc[_PUBLISH_JOB]["before_script"].append("pip install --quiet requests")
    return doc, lock


def _unpin_lock(doc, lock):
    return doc, re.sub(r"^([A-Za-z0-9][A-Za-z0-9._-]*)==\S+", r"\1>=0", lock, count=1, flags=re.M)


def _unhash_lock(doc, lock):
    first = _lock_entries(lock)[0].split()[0]
    return doc, lock + f"\n{first.split('==')[0]}-extra==1.0\n"


def _short_hash(doc, lock):
    return doc, re.sub(r"(--hash=sha256:[0-9a-f]{63})[0-9a-f]", r"\1", lock, count=1)


def _empty_lock(doc, lock):
    return doc, "# nothing\n"


def _default_after_script(doc, lock):
    doc["default"] = {"after_script": ["pip install --quiet requests"]}
    return doc, lock


def _image_by_tag(doc, lock):
    doc[_PUBLISH_JOB]["image"] = doc[_PUBLISH_JOB]["image"].split("@")[0]
    return doc, lock


def _apt_with_token(doc, lock):
    job = doc[_PUBLISH_JOB]
    job["before_script"] = ["apt-get update -qq && apt-get install -y -qq git" if "apt-get" in e else e
                            for e in job["before_script"]]
    return doc, lock


def _apt_second_command_with_token(doc, lock):
    job = doc[_PUBLISH_JOB]
    job["before_script"] = ["env -u GITHUB_TOKEN apt-get update -qq && apt-get install -y -qq git" if "apt-get" in e
                            else e for e in job["before_script"]]
    return doc, lock


def _keep_token_remote(doc, lock):
    del doc[_PUBLISH_JOB]["after_script"]
    return doc, lock


def _top_level_after_script(doc, lock):
    doc["after_script"] = ["pip install --quiet requests"]
    return doc, lock


def _default_hook(doc, lock):
    doc["default"] = {"hooks": {"pre_get_sources_script": ["pip install --quiet requests"]}}
    return doc, lock


@pytest.mark.skipif(not _TOKEN_CI.is_file(), reason=".gitlab-ci.yml is not shipped to the public mirror")
@pytest.mark.parametrize("mutate", [_swap_install(" --require-hashes", ""), _swap_install(" --only-binary :all:", ""),
                                    _swap_install(" --no-deps", ""), _swap_install("env -u GITHUB_TOKEN ", ""),
                                    _second_install, _unpin_lock, _unhash_lock, _short_hash, _empty_lock,
                                    _default_after_script, _top_level_after_script, _default_hook,
                                    _image_by_tag, _apt_with_token, _apt_second_command_with_token,
                                    _keep_token_remote],
                         ids=lambda f: f.__name__)
def test_publish_install_mutants_are_caught(mutate):
    doc, lock = _token_doc(), _LOCK.read_text()
    mdoc, mlock = mutate(copy.deepcopy(doc), lock)
    assert (mdoc, mlock) != (doc, lock), "mutant changed nothing; the job text moved, update the mutant"
    assert _publish_install_problems(mdoc, mlock) != []



# --- stage-owner-node-tests (prompt 473) --------------------------------------------------------------------------
# The stage-owner lock tests need node (aws_cdk/jsii) and skip without it, so the job exists only to run them unskipped:
# blocking, on main only, with node installed, and with its skip-and-count gate after pytest.
# MUTANTS (caught): the gate step dropped; allow_failure true; the rule widened to every pipeline; nodejs dropped; the
# stage-owner test file dropped from the pytest line.
_SO_JOB = "stage-owner-node-tests"


def _stage_owner_job_problems(doc: dict) -> list[str]:
    job = doc.get(_SO_JOB) or {}
    problems = []
    if job.get("allow_failure") is not False:
        problems.append(f"{_SO_JOB} must be blocking")
    if [r.get("if") for r in job.get("rules") or []] != ["$CI_COMMIT_BRANCH == $CI_DEFAULT_BRANCH"]:
        problems.append(f"{_SO_JOB} must run on main only: {job.get('rules')!r}")
    if "nodejs" not in str(job.get("before_script")):
        problems.append(f"{_SO_JOB} must install node")
    script = [str(e) for e in job.get("script") or []]
    runs = [e for e in script if "-m pytest" in e]
    if len(runs) != 1 or "deployment/scripts/tests/test_stage_owner_script.py" not in runs[0]:
        problems.append(f"{_SO_JOB} must run test_stage_owner_script.py: {runs!r}")
    gate = [e for e in script if 'c.find("skipped") is not None' in e and "len(owner) < 27" in e]
    if len(gate) != 1 or not runs or script.index(gate[0]) < script.index(runs[0]):
        problems.append(f"{_SO_JOB} needs its skip-and-count gate after pytest")
    return problems


def test_stage_owner_node_job_runs_the_lock_tests_unskipped():
    assert _stage_owner_job_problems(_doc()) == []


def _so_drop_gate(doc):
    doc[_SO_JOB]["script"] = [e for e in doc[_SO_JOB]["script"] if "skipped" not in str(e)]


def _so_allow_failure(doc):
    doc[_SO_JOB]["allow_failure"] = True


def _so_every_pipeline(doc):
    doc[_SO_JOB]["rules"] = [{"changes": ["deployment/**/*"]}]


def _so_no_node(doc):
    doc[_SO_JOB]["before_script"] = [str(e).replace(" nodejs", "") for e in doc[_SO_JOB]["before_script"]]


def _so_no_lock_tests(doc):
    doc[_SO_JOB]["script"] = [str(e).replace("deployment/scripts/tests/test_stage_owner_script.py", "")
                              for e in doc[_SO_JOB]["script"]]


@pytest.mark.parametrize("mutate", [_so_drop_gate, _so_allow_failure, _so_every_pipeline, _so_no_node,
                                    _so_no_lock_tests], ids=lambda f: f.__name__)
def test_stage_owner_node_job_mutants_are_caught(mutate):
    doc = _doc()
    mutated = copy.deepcopy(doc)
    mutate(mutated)
    assert mutated != doc, "mutant changed nothing; the job text moved, update the mutant"
    assert _stage_owner_job_problems(mutated) != []


# --- Runner size of the jobs that run `vite build` (issues/2026-12-24-test-vite-build-heap/) -------------------------
# An untagged job runs on size:small (1 CPU, 2 GB for the whole job). cms-ui-vitest (publicAssets.test.ts) and
# cms-ui-bundle-hygiene run `vite build`, which needs ~1.7 GB on its own: on size:small it hit the heap limit or was
# OOM-killed (v0.6.2 tag pipeline #4798831). Both must ask for at least size:medium (2 CPUs, 8 GB) and name an arch,
# because a job with an arch tag but no size tag can land on any size.
_VITE_BUILD_JOBS = ("cms-ui-vitest", "cms-ui-bundle-hygiene")
_ENOUGH_FOR_VITE_BUILD = {"size:medium", "size:large", "size:xlarge", "size:2xlarge", "size:3xlarge"}


def _vite_build_runner_problems(doc: dict) -> list[str]:
    problems = []
    for name in _VITE_BUILD_JOBS:
        tags = (doc.get(name) or {}).get("tags") or []
        sizes = [t for t in tags if isinstance(t, str) and t.startswith("size:")]
        arches = [t for t in tags if isinstance(t, str) and t.startswith("arch:")]
        if len(sizes) != 1 or sizes[0] not in _ENOUGH_FOR_VITE_BUILD:
            problems.append(f"{name}: needs one size tag of at least size:medium, has {sizes}")
        if len(arches) != 1:
            problems.append(f"{name}: needs one arch tag, has {arches}")
    return problems


def test_vite_build_jobs_run_on_a_runner_with_enough_memory():
    assert _vite_build_runner_problems(_doc()) == []


@pytest.mark.parametrize(
    "mutate",
    [
        lambda d: d["cms-ui-vitest"].pop("tags"),
        lambda d: d["cms-ui-bundle-hygiene"].__setitem__("tags", ["arch:amd64", "size:small"]),
        lambda d: d["cms-ui-bundle-hygiene"].__setitem__("tags", ["arch:amd64"]),
        lambda d: d["cms-ui-vitest"].__setitem__("tags", ["size:medium"]),
    ],
    ids=["vitest-untagged", "hygiene-small", "hygiene-no-size", "vitest-no-arch"],
)
def test_vite_build_runner_mutants_are_caught(mutate):
    doc = copy.deepcopy(_doc())
    mutate(doc)
    assert _vite_build_runner_problems(doc) != []


# --- Jobs that read shared/ check out the submodule (issues/2026-12-24-publish-job-no-submodule/) --------------------
# publish_to_github flattens shared/ from the initialised submodule and never fetches it; v0.6.2's first publish run
# stopped at "Submodule flatten failed" because the job had no GIT_SUBMODULE_STRATEGY.
_SHARED_READING_JOBS = ("publish_to_github", "verify-publish-archive-clean", "shared-pointer", "data-processing-tests")


def _submodule_problems(doc: dict) -> list[str]:
    return [
        f"{name}: GIT_SUBMODULE_STRATEGY is not recursive"
        for name in _SHARED_READING_JOBS
        if ((doc.get(name) or {}).get("variables") or {}).get("GIT_SUBMODULE_STRATEGY") != "recursive"
    ]


def test_jobs_that_read_shared_check_out_the_submodule():
    assert _submodule_problems(_doc()) == []


@pytest.mark.parametrize("value", [None, "normal", "none"], ids=["absent", "normal", "none"])
@pytest.mark.parametrize("job", _SHARED_READING_JOBS)
def test_submodule_mutants_are_caught(job, value):
    doc = copy.deepcopy(_doc())
    if value is None:
        doc[job]["variables"].pop("GIT_SUBMODULE_STRATEGY", None)
    else:
        doc[job]["variables"]["GIT_SUBMODULE_STRATEGY"] = value
    assert _submodule_problems(doc) != []
