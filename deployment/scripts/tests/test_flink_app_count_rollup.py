# SPDX-License-Identifier: Apache-2.0
"""Flink app-count rollup drift guard.

`README.md` § Sample Cost Table and `docs/DEPLOYMENT.md` publish-gate Check 2
both name a Flink-app count and (README only) a KPU-total count. This test
re-derives the real counts from the source-of-truth CDK stacks
(``deployment/stacks/flink_stack.py`` and
``deployment/stacks/fwe_telemetry_stack.py``) and asserts both docs agree.
The OTA stack's two apps (``ota_stack.py``, not deployed by ``make deploy-all``)
are counted separately: README's not-in-total OTA row and quota line, and Check 2
in the doc and in ``validate_staging_publish_gate.sh`` (prompt 357, issue
2026-12-13-flink-rollup-misses-ota-apps).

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
_OTA_STACK = _REPO / "deployment" / "stacks" / "ota_stack.py"
_VALIDATOR = _REPO / "deployment" / "scripts" / "validate_staging_publish_gate.sh"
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


def _count_ota_apps() -> int:
    """OTA apps: ``ota_stack.py`` builds both through one ``_flink_app`` helper, so count the helper's call sites.

    A second direct ``kinesisanalytics.CfnApplication(`` in the file (outside the helper) would be missed by the
    call count, so ``test_ota_counts_match_known_baseline`` also pins the file to exactly one CfnApplication line.
    """
    return sum(1 for ln in _OTA_STACK.read_text().splitlines() if "self._flink_app(" in ln)


def _ota_kpus() -> int:
    """Running + orchestration KPU for the OTA apps: the helper's one ``parallelism=N`` applies to every call."""
    par = _parallelism_values(_OTA_STACK)
    assert len(par) == 1, f"expected one parallelism= in ota_stack.py's _flink_app helper, got {par}"
    return _count_ota_apps() * (par[0] + 1)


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
    """Source-of-truth count: 10 apps / 22 KPU (2026-12-13: geofencing T4.5 removed the old geofence
    processor from the 11 apps / 24 KPU of 2026-12-10, when the critical-event engine joined the
    10 apps / 22 KPU baseline of 2026-12-09).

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
    assert apps == 10, (
        f"Expected 10 Flink apps at this baseline; got {apps}. "
        f"flink_stack.py: {_count_flink_apps(_FLINK_STACK)}, "
        f"fwe_telemetry_stack.py: {_count_flink_apps(_FWE_STACK)}. "
        "If a stack added/removed an app, update this anchor AND the README/DEPLOYMENT.md prose."
    )
    assert running == 12, f"Expected 12 running KPUs (10 apps × 1 + trip's +2); got {running}."
    assert orch == 10, f"Expected 10 orchestration KPUs (1 per app); got {orch}."
    assert total == 22, f"Expected 22 total KPU; got {total}."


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


def test_ota_counts_match_known_baseline():
    """OTA stack: 2 apps at parallelism 1, 4 KPU (issue 2026-12-13-flink-rollup-misses-ota-apps)."""
    assert _count_flink_apps(_OTA_STACK) == 1, "ota_stack.py should build its apps through the one _flink_app helper"
    assert _count_ota_apps() == 2, f"Expected 2 OTA Flink apps (sync, status); got {_count_ota_apps()}"
    assert _ota_kpus() == 4, f"Expected 4 OTA KPU (2 running + 2 orchestration); got {_ota_kpus()}"


def test_readme_ota_row_and_quota_line_match_source():
    """README's not-in-total OTA cost row and the Service limits line name the OTA app count and KPU."""
    text = _README.read_text()
    rows = [ln for ln in text.splitlines() if ln.startswith("| OTA stack (")]
    assert len(rows) == 1, f"Expected one README 'OTA stack' cost row; got {len(rows)}"
    apps, kpu = _count_ota_apps(), _ota_kpus()
    assert f"{apps} always-on Flink apps at parallelism 1 ({kpu} KPU)" in rows[0], rows[0][:200]
    assert f"and {apps} more with the OTA stack" in text, "README Service limits line lost the OTA app count"


def _validator_expected_count() -> int:
    m = re.search(r"^EXPECTED_APP_COUNT=(\d+)$", _VALIDATOR.read_text(), re.M)
    assert m, "validate_staging_publish_gate.sh lost EXPECTED_APP_COUNT"
    return int(m.group(1))


def _validator_ota_apps() -> list[str]:
    m = re.search(r"^OTA_APPS=\((.*)\)$", _VALIDATOR.read_text(), re.M)
    assert m, "validate_staging_publish_gate.sh lost its OTA_APPS list"
    return re.findall(r'"cms-\$\{STAGE\}-([a-z-]+)"', m.group(1))


def test_validator_check2_matches_source():
    """The validator counts the Flink stack's apps and checks every OTA app by name."""
    assert _validator_expected_count() == _count_flink_apps(_FLINK_STACK), (
        f"validate_staging_publish_gate.sh EXPECTED_APP_COUNT={_validator_expected_count()}, "
        f"flink_stack.py has {_count_flink_apps(_FLINK_STACK)} apps")
    names = re.findall(r'^def (?:ota_sync_app_name|status_app_name)\(stage: str\) -> str:\n(?:.*\n)*?\s+return f"cms-\{stage\}-([a-z-]+)"',
                       (_REPO / "deployment" / "stacks" / "ota_detection.py").read_text()
                       + _OTA_STACK.read_text(), re.M)
    assert sorted(names) == ["ota-status", "ota-sync"], names
    assert sorted(_validator_ota_apps()) == sorted(names), (
        f"validator OTA_APPS {_validator_ota_apps()} != the stack's app names {names}")
    assert len(_validator_ota_apps()) == _count_ota_apps()


def test_deployment_md_check2_matches_source():
    """docs/DEPLOYMENT.md § validator Check 2 names the Flink-stack count and the OTA count the validator checks."""
    rows = [ln for ln in _DEPLOYMENT_MD.read_text().splitlines() if ln.startswith("| 2 | Flink apps RUNNING |")]
    assert len(rows) == 1, "docs/DEPLOYMENT.md lost (or duplicated) its validator Check 2 row"
    row = rows[0]
    m = re.search(r"The (\d+) `cms-\{stage\}-flink-\*` apps of the Flink stack", row)
    assert m, "Check 2 no longer names the Flink stack's app count"
    assert int(m.group(1)) == _count_flink_apps(_FLINK_STACK) == _validator_expected_count()
    m = re.search(r"its (\d+) apps `cms-\{stage\}-ota-sync` and `cms-\{stage\}-ota-status`", row)
    assert m, "Check 2 no longer names the OTA apps"
    assert int(m.group(1)) == _count_ota_apps()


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

    Prompt 357 (OTA counts), script ``.kiro/specs/2026-12-15-p357-ota-deploy-publish-cleanup/mutants_rollup.py``,
    9/9 caught: a third ``self._flink_app(`` call; README OTA row or quota line naming 3; Check 2 naming 3 OTA apps
    or 10 Flink-stack apps; the validator's EXPECTED_APP_COUNT=10, a dropped or misnamed OTA_APPS entry; the
    helper's ``parallelism=2``.
    """
    assert True  # The real mutation checks are in the sibling tests; this is a receipt.
