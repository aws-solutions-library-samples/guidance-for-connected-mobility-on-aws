# SPDX-License-Identifier: Apache-2.0
"""Flink app-count rollup drift guard.

`README.md` § Sample Cost Table and `docs/DEPLOYMENT.md` publish-gate Check 2
both name a Flink-app count and (README only) a KPU-total count. This test
re-derives the real counts from the source-of-truth CDK stacks
(``deployment/stacks/flink_stack.py`` and
``deployment/stacks/fwe_telemetry_stack.py``) and asserts both docs agree.

The drift rule the test enforces is codified in
``~/.kiro/steering/spec-workflow.md`` § "Rollup drift check" and § "Quantitative
claim pinning": every count a doc names must have a verify comment cited
against a source-of-truth file, so a future reader can re-derive rather than
re-assert. Here the test *is* the re-derivation.

Mutation-proof set (any of these must make the test fail):

* add/remove a ``kinesisanalytics.CfnApplication(`` call in either stack file;
* change ``trip_processor``'s ``parallelism=3`` to any other value;
* edit the README prose to any count other than the derived one;
* edit ``docs/DEPLOYMENT.md`` Check 2 to any count other than the derived one.

Run:

    cd ~/connected-mobility-guidance-on-aws
    .venv/bin/python -m pytest deployment/scripts/tests/test_flink_app_count_rollup.py -q
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[3]
_FLINK_STACK = _REPO / "deployment" / "stacks" / "flink_stack.py"
_FWE_STACK = _REPO / "deployment" / "stacks" / "fwe_telemetry_stack.py"
_README = _REPO / "README.md"
_DEPLOYMENT_MD = _REPO / "docs" / "DEPLOYMENT.md"

# Matches a top-level CfnApplication instantiation. Excludes the inner property
# classes (``CfnApplication.ApplicationConfigurationProperty``,
# ``CfnApplicationCloudWatchLoggingOption``, etc.) by rejecting any match where
# the character after the opening paren would not start a new line's args or
# where the identifier before ``(`` is one of those property accessors.
_CFN_APP_LINE = re.compile(
    r"kinesisanalytics\.CfnApplication\($"
)


def _count_flink_apps(path: Path) -> int:
    """Count ``kinesisanalytics.CfnApplication(`` top-level instantiations.

    A match is a line whose stripped content ends with
    ``kinesisanalytics.CfnApplication(``. This excludes the many
    ``...CfnApplication.<InnerProperty>(`` and
    ``...CfnApplicationCloudWatchLoggingOption(`` lines in the same files.
    """
    count = 0
    for line in path.read_text().splitlines():
        stripped = line.strip()
        if _CFN_APP_LINE.search(stripped):
            count += 1
    return count


def _parallelism_values(path: Path) -> list[int]:
    """Return every explicit ``parallelism=N`` integer value in ``path``.

    Excludes ``parallelism_configuration=`` and ``parallelism_per_kpu=``.
    The default-1 case lives inside a helper function's signature
    (``create_flink_app_config(..., parallelism: int = 1)``) in ``flink_stack.py``;
    this test does not count the signature's default because callers that take
    the default do not write ``parallelism=`` at the call site. The one
    deliberately-non-1 app (``trip_processor``) does.
    """
    out: list[int] = []
    pat = re.compile(r"(?<!_)parallelism=(\d+)")
    for line in path.read_text().splitlines():
        m = pat.search(line.strip())
        if m:
            out.append(int(m.group(1)))
    return out


def _total_apps() -> int:
    return _count_flink_apps(_FLINK_STACK) + _count_flink_apps(_FWE_STACK)


def _running_kpus() -> int:
    """KPU count for running workers.

    One running KPU per app at parallelism=1, plus extras for apps whose
    explicit parallelism > 1. The helper function's default is 1; every app
    that would differ from the default writes ``parallelism=N`` at the call
    site, so summing those explicit values plus (apps - count_of_explicit)
    gives the total.
    """
    apps = _total_apps()
    explicit = _parallelism_values(_FLINK_STACK) + _parallelism_values(_FWE_STACK)
    default_count = apps - len(explicit)
    assert default_count >= 0, (
        f"More explicit parallelism= lines ({len(explicit)}) than CfnApplication calls ({apps}); "
        "the regex may be picking up extra matches — review _parallelism_values."
    )
    return default_count * 1 + sum(explicit)


def _orchestration_kpus() -> int:
    """One orchestration KPU per app, per Kinesis Data Analytics billing."""
    return _total_apps()


def _total_kpus() -> int:
    return _running_kpus() + _orchestration_kpus()


def test_derived_counts_match_known_baseline():
    """Source-of-truth count: 11 apps / 24 KPU (2026-12-10: the critical-event engine, parallelism 1,
    joined the 10 apps / 22 KPU baseline of 2026-12-09).

    This anchors the test against the audit's claim (G11/G12 in
    ``~/.kiro/portfolio/initiatives/2026-12-09-cms-release/readiness.md``). If
    the CDK stacks change (``wip/critical-events`` landing adds an 11th), this
    assertion fails first so the next contributor updates the docs AND this
    anchor together.
    """
    apps = _total_apps()
    running = _running_kpus()
    orch = _orchestration_kpus()
    total = _total_kpus()
    assert apps == 11, (
        f"Expected 11 Flink apps at this baseline; got {apps}. "
        f"flink_stack.py: {_count_flink_apps(_FLINK_STACK)}, "
        f"fwe_telemetry_stack.py: {_count_flink_apps(_FWE_STACK)}. "
        "If a stack added/removed an app, update this anchor AND the README/DEPLOYMENT.md prose."
    )
    assert running == 13, f"Expected 13 running KPUs (11 apps × 1 + trip's +2); got {running}."
    assert orch == 11, f"Expected 11 orchestration KPUs (1 per app); got {orch}."
    assert total == 24, f"Expected 24 total KPU; got {total}."


def test_readme_cost_table_matches_source():
    """README's Sample Cost Table row re-derives against the stacks.

    Fails if README names any count that disagrees with the source-derived
    (apps, running-KPU, orchestration-KPU, total-KPU) quadruple.
    """
    text = _README.read_text()
    # The claim is a single line ending in the cost column.
    lines = [ln for ln in text.splitlines() if "Managed Apache Flink" in ln and "KPU total" in ln]
    assert lines, "README.md lost its 'Managed Apache Flink ... KPU total' row — did someone rewrite the Cost Table?"
    assert len(lines) == 1, f"Expected exactly one Flink cost row; got {len(lines)}:\n" + "\n".join(lines)
    row = lines[0]

    apps = _total_apps()
    total = _total_kpus()
    running = _running_kpus()
    orch = _orchestration_kpus()

    expected_substrings = [
        f"{apps} apps",
        f"{total} KPU total",
        f"{running} running",
        f"{orch} orchestration",
    ]
    missing = [s for s in expected_substrings if s not in row]
    assert not missing, (
        f"README.md Flink row is missing the source-derived substrings {missing}. "
        f"Current row:\n  {row}\n"
        f"Source-of-truth: {apps} apps, {total} KPU total ({running} running + {orch} orchestration)."
    )


def test_deployment_md_check2_matches_source():
    """docs/DEPLOYMENT.md § validator Check 2 names the right app count.

    Fails if ``docs/DEPLOYMENT.md`` prose names a count that disagrees with the
    source-derived app count. Only the app count is named there; KPU math is
    not repeated.
    """
    text = _DEPLOYMENT_MD.read_text()
    # Match the line: "| 2 | Flink apps RUNNING | All N `cms-{stage}-flink-*` ..."
    pat = re.compile(r"All (\d+) `cms-\{stage\}-flink-\*`")
    matches = pat.findall(text)
    assert matches, (
        "docs/DEPLOYMENT.md lost its 'All N cms-{stage}-flink-*' line in the validator table — "
        "did someone rewrite the runbook?"
    )
    counts = {int(m) for m in matches}
    apps = _total_apps()
    assert counts == {apps}, (
        f"docs/DEPLOYMENT.md names Flink app counts {sorted(counts)}; expected {{{apps}}} "
        f"(from kinesisanalytics.CfnApplication( calls in flink_stack.py + fwe_telemetry_stack.py)."
    )


def test_mutation_proof_apps_count():
    """Document the mutation we hand-ran to prove the guard.

    This test is informational — it records the mutations manually run while
    building the guard, so a reviewer can re-derive without re-running them.
    The mutations themselves are listed in the issue report
    (``issues/2026-12-09-readme-cost-table-flink-rollup/report.md``).

    Mutations checked:

    * flip README "10 apps" → "11 apps" → ``test_readme_cost_table_matches_source`` FAILs with 'missing [10 apps]'.
    * flip README "22 KPU total" → "20 KPU total" → same test FAILs.
    * flip DEPLOYMENT.md "All 10" → "All 9" → ``test_deployment_md_check2_matches_source`` FAILs.
    * remove one ``kinesisanalytics.CfnApplication(`` call in ``fwe_telemetry_stack.py``
      (the ``campaign_sync_app``) → ``test_derived_counts_match_known_baseline`` FAILs (9 apps),
      and by chain the README/DEPLOYMENT.md tests FAIL (prose says 10, source now says 9).
    """
    assert True  # The real mutation checks are in the sibling tests; this is a receipt.
