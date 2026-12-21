# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""GitLab CI jobs that install third-party npm packages never run on tag pipelines.

Tag pipelines are where ``publish_to_github`` runs with the Protected ``GITHUB_TOKEN``, and ``changes:`` is true for a
new tag, so a job whose rules are only ``changes:`` runs there with the token in its environment
(issues/2026-12-14-cs-portal-vitest-not-in-ci/, prompt 277 item 2). Each such job must start its rules with
``if: $CI_COMMIT_TAG`` / ``when: never``; GitLab takes the first matching rule.

``.gitlab-ci.yml`` is publish-excluded, so the test skips on a mirror-shaped tree.

MUTANTS (caught): the tag rule removed from frontend-typecheck-ratchet, or moved after ``changes:``; a new job running
``npm ci`` with only a ``changes:`` rule.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

yaml = pytest.importorskip("yaml")

_CI = Path(__file__).resolve().parents[2] / ".gitlab-ci.yml"
_KNOWN = {"frontend-typecheck-ratchet", "cs-portal-vitest", "cms-ui-vitest"}
_NPM = re.compile(r"\b(yarn|npm|npx|corepack)\b")


def _npm_jobs(doc: dict) -> set[str]:
    """Every job whose before_script or script runs yarn/npm/npx/corepack."""
    out = set()
    for name, job in doc.items():
        if not isinstance(job, dict):
            continue
        lines = [*(job.get("before_script") or []), *(job.get("script") or [])]
        if any(_NPM.search(str(ln)) for ln in lines):
            out.add(name)
    return out


@pytest.mark.skipif(not _CI.is_file(), reason=".gitlab-ci.yml is not shipped to the public mirror")
def test_every_npm_job_skips_tag_pipelines():
    doc = yaml.safe_load(_CI.read_text())
    jobs = _npm_jobs(doc)
    assert _KNOWN <= jobs, f"the npm-job finder missed {_KNOWN - jobs}"
    bad = {j: doc[j].get("rules", [None])[0] for j in jobs
           if not doc[j].get("rules") or doc[j]["rules"][0] != {"if": "$CI_COMMIT_TAG", "when": "never"}}
    assert not bad, bad
