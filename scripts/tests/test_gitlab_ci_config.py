# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Shape of .gitlab-ci.yml that GitLab checks before it runs any job.

1. Every ``script`` / ``before_script`` / ``after_script`` entry is a string. An unquoted
   ``- echo "── pre-commit hook: public clone ──"`` is a YAML mapping (colon-space), GitLab rejects the
   whole file ("yaml invalid", 0 jobs) and no job runs, so no CI job can report it
   (issues/2026-12-18-gitlab-ci-yaml-invalid/: every CMS pipeline from 12-16 to 12-18).
2. ``workflow: rules`` starts pipelines only for main, tags and merge requests (prompt 434), and a
   ``vX.Y.Z`` tag pipeline still offers ``publish_to_github``.

``.gitlab-ci.yml`` is publish-excluded, so the tests skip on a mirror-shaped tree.

MUTANTS (caught): the colon echo line unquoted again (test_a_colon_echo_line_is_caught); the workflow
block removed or its tag rule dropped (test_workflow_*). Dropping the final ``when: never`` is an equivalent
mutant (GitLab starts no pipeline when no workflow rule matches); it stays for the reader.
"""
from __future__ import annotations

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
