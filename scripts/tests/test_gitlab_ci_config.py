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
4. ``cms-ui-vitest`` runs as 6 shards of 1 worker, each one shard of the suite, and the node:test scripts run once; both CMS UI
   vitest jobs pass ``--pool=forks`` (the config's threads pool hangs on Linux) (prompt 462).
5. The CMS UI bundle hygiene test runs in exactly one job: ``cms-ui-vitest`` excludes it iff
   ``cms-ui-bundle-hygiene`` runs it (and only it), and the two jobs share image, install and ``rules``
   (issues/2026-12-21-cms-ui-vitest-bundle-build-oom/).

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
    if job.get("parallel") != 6:
        problems.append(f"parallel is {job.get('parallel')!r}, want 6")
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


def test_vitest_runs_as_six_one_worker_shards():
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
