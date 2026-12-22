# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Guard: every Makefile target that ``cdk synth``/``deploy``s the CS UI stack
MUST build ``modules/connected_services_ui`` first, before the ``cdk`` call.

Prevention half of
``issues/2026-09-13-cs-ui-deploy-ships-stale-dist-no-build-step/``.

The defect this guards against is NOT a code defect and no existing test could
see it. ``connected_services_ui_stack.py`` ships the bundle via
``s3deploy.Source.asset("../modules/connected_services_ui/dist")`` and ``dist/``
is gitignored (``modules/connected_services_ui/.gitignore:2``), so without a
build step in the Makefile recipe the deploy publishes whatever bundle happens
to be on the operator's disk — corresponding to no particular commit.

That is not hypothetical: on 2026-09-12 ``deploy-connected-services`` shipped a
5-day-old ``dist/`` containing none of T3.5/T3.6, while ``runtime-config.js``
(``Source.data``, generated at synth) updated correctly and made the deploy look
successful. The deploy exited 0, CloudFront refreshed, and the application was
unchanged.

So the contract asserted here is the one nobody owned:

    target runs ``cdk {synth,deploy} ... cms-{stage}-connected-services-ui``
      ==>  recipe builds ``modules/connected_services_ui`` *before* the cdk call

Target-independent on purpose: a future ``diff-connected-services`` or
``redeploy-connected-services`` target picks up the same requirement without
anyone having to remember to add it here.

Deliberately source-text based rather than a synth assertion: the bug lives in
the Makefile recipe, which CDK never parses, so no amount of ``cdk synth``
inspection can reach it. Same approach as
``deployment/stacks/tests/test_connected_services_ui_context_threading.py``.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
_MAKEFILE = _REPO_ROOT / "deployment" / "Makefile"
_STACK = _REPO_ROOT / "deployment" / "stacks" / "connected_services_ui_stack.py"
_UI_MODULE = _REPO_ROOT / "modules" / "connected_services_ui"
_UI_MODULE_REL = "modules/connected_services_ui"

# The stack name the targets act on. Discovered-not-hardcoded on purpose: if the
# stack is renamed and this literal goes stale, every assertion below becomes
# vacuous while still passing. The anti-vacuity test below catches that case.
_STACK_SUFFIX = "connected-services-ui"


def _read(path: Path) -> str:
    assert path.is_file(), f"expected to exist: {path}"
    text = path.read_text(encoding="utf-8")
    assert text.strip(), f"unexpectedly empty: {path}"
    return text


def _iter_targets(makefile_text: str) -> list[tuple[str, int]]:
    """Yield ``(target_name, body_start_offset)`` for every target definition.

    A target line looks like ``name: deps  ## help`` and starts in column 0.
    We skip ``.PHONY:`` and variable-assignment lines.
    """
    out: list[tuple[str, int]] = []
    for m in re.finditer(
        r"(?m)^(?!\.PHONY)([A-Za-z0-9_.\-]+)[ \t]*:(?![=:])", makefile_text
    ):
        name = m.group(1)
        # Skip pattern rules (contain '%') and variable targets.
        if "%" in name:
            continue
        # Skip the ``.<name>:`` convention like ``.PHONY``.
        if name.startswith("."):
            continue
        # Body starts after the end of this line.
        nl = makefile_text.find("\n", m.end())
        if nl == -1:
            continue
        out.append((name, nl + 1))
    return out


def _target_body(makefile_text: str, start: int) -> str:
    """Return the recipe body starting at ``start``.

    The recipe ends at the next line that starts in column 0 with a target or
    directive (``.PHONY``, ``#``). Lines inside a backslash-continued line are
    skipped — same convention as
    ``test_connected_services_ui_context_threading.py::_target_body``.
    """
    rest = makefile_text[start:]
    end = len(rest)
    for m in re.finditer(r"\n(?=[A-Za-z0-9_.\-]+\s*:|\.PHONY|#)", rest):
        if rest[: m.start()].rstrip().endswith("\\"):
            continue
        end = m.start()
        break
    return rest[:end]


def _targets_that_cdk_the_cs_ui_stack(makefile_text: str) -> dict[str, str]:
    """Discover every target whose recipe ``cdk synth``/``deploy``s the CS UI stack.

    Returns ``{target_name: recipe_body}``. Empty return is caught by the
    anti-vacuity test, which turns silent-skip into a loud failure.
    """
    hits: dict[str, str] = {}
    stack_token = f"cms-$(DEPLOYMENT_STAGE)-{_STACK_SUFFIX}"
    for name, body_start in _iter_targets(makefile_text):
        body = _target_body(makefile_text, body_start)
        # Must invoke `cdk synth` or `cdk deploy` AND name the CS UI stack.
        if re.search(r"\bcdk\s+(?:synth|deploy)\b", body) and stack_token in body:
            hits[name] = body
    return hits


# ---------------------------------------------------------------------------
# Anti-vacuity: catch the "regex matches nothing" / "stack renamed" failure modes
# ---------------------------------------------------------------------------


def test_anti_vacuity_stack_file_still_uses_source_asset_dist() -> None:
    """The guard only exists because the stack ships a disk-read asset.

    If someone moves the frontend to an inline source (``Source.data``) or an
    SPA-build pipeline that writes directly to S3, this test should FAIL
    LOUDLY — the operator should either revive the invariant for the new path
    or delete this file in the same commit.
    """
    stack_text = _read(_STACK)
    expected_fragment = f'Source.asset("../{_UI_MODULE_REL}/dist")'
    assert expected_fragment in stack_text, (
        f"{_STACK.name} no longer contains {expected_fragment!r}. If the CS UI "
        "stack has moved off disk-read assets, the ships-stale-dist invariant "
        "no longer applies and this file should be deleted (or rewritten for "
        "the new asset source). Do NOT 'fix' the test by removing this check — "
        "that is the vacuous-pass mode."
    )


def test_anti_vacuity_cs_ui_module_still_builds_to_dist() -> None:
    """The build step this test guards is ``npm run build`` in the CS UI module.

    If the module's ``package.json`` no longer defines a ``build`` script, or
    the module path moves, the ``npm run build`` string this test treats as
    the build step would be wrong — the suite would still assert its presence,
    but presence of a dead command is not the property. Catch that here.
    """
    package_json = _UI_MODULE / "package.json"
    text = _read(package_json)
    # The script line looks like:  "build": "vite build",
    assert re.search(r'"build"\s*:\s*"[^"]+"', text), (
        f"{package_json} does not declare a ``build`` script. The Makefile "
        "targets invoke ``npm run build`` in this module — if the build "
        "entrypoint moved, update ``_BUILD_MARKER`` in this test to match."
    )


def test_anti_vacuity_at_least_one_cs_ui_cdk_target_exists() -> None:
    """At least one Makefile target must ``cdk`` the CS UI stack.

    If zero targets match, every parametrized assertion below is vacuous and
    pytest would silently report ``PASSED`` with no cases run. Make that case
    loud.
    """
    makefile_text = _read(_MAKEFILE)
    hits = _targets_that_cdk_the_cs_ui_stack(makefile_text)
    assert hits, (
        "No Makefile target invokes ``cdk synth`` or ``cdk deploy`` on "
        f"``cms-$(DEPLOYMENT_STAGE)-{_STACK_SUFFIX}``. Either the stack was "
        "renamed (update _STACK_SUFFIX in this test) or the targets were "
        "removed (then this test should be deleted along with the stack)."
    )
    # Belt and braces: the two documented targets must be present. If a future
    # refactor renames them, the discovery above still protects the property;
    # the names are listed here only to make the failure message legible.
    expected = {"synth-connected-services", "deploy-connected-services"}
    missing = expected - hits.keys()
    assert not missing, (
        f"Expected the following CS UI cdk targets to be discovered: {sorted(expected)}. "
        f"Missing: {sorted(missing)}. If a target was renamed, discovery still "
        "catches the invariant via `cdk synth|deploy ... cms-{stage}-connected-services-ui` "
        "— this listing is only to keep the failure legible."
    )


# ---------------------------------------------------------------------------
# The contract: build the frontend, before cdk, in the right module
# ---------------------------------------------------------------------------


# ``npm run build`` is the current entrypoint. ``vite build`` directly (which
# ``refresh-recalls-ui`` uses for the main UI) would also satisfy the invariant
# because it produces the same ``dist/`` the stack reads. Keep this list narrow
# but not literal-to-``npm run build``: tests that pin the exact command string
# turn a correct refactor into a false failure.
_BUILD_CMDS = (
    "npm run build",
    "yarn build",
    "vite build",
    "npm run -s build",
)


def _target_names_that_cdk_the_stack() -> list[str]:
    """Pytest parametrization helper: discovered at collection time."""
    try:
        return sorted(_targets_that_cdk_the_cs_ui_stack(_read(_MAKEFILE)))
    except AssertionError:
        # Let the anti-vacuity test above own the error reporting.
        return []


@pytest.mark.parametrize("target", _target_names_that_cdk_the_stack())
def test_target_builds_cs_ui_before_cdk(target: str) -> None:
    """THE contract: the recipe must build the CS UI module, before the cdk call.

    A build step that fires AFTER ``cdk deploy`` would still leave the deploy
    publishing yesterday's bundle — asserting the order, not just presence, is
    what makes this test non-vacuous.
    """
    body = _targets_that_cdk_the_cs_ui_stack(_read(_MAKEFILE))[target]

    # 1. The build command appears at all.
    build_matches = [cmd for cmd in _BUILD_CMDS if cmd in body]
    assert build_matches, (
        f"Makefile target {target!r} invokes cdk on the CS UI stack but does "
        "NOT run a frontend build in its recipe. The stack ships "
        f"``Source.asset('../{_UI_MODULE_REL}/dist')``, and ``dist/`` is "
        "gitignored — so without a build step the deploy publishes whatever "
        "bundle happens to be on the operator's disk, corresponding to no "
        "particular commit.\n"
        "\n"
        f"Expected one of {list(_BUILD_CMDS)} in the recipe.\n"
        "\n"
        f"Fix: add a build line to {target}, e.g.\n"
        f"    @cd $(CURDIR)/../{_UI_MODULE_REL} && npm run build\n"
        "\n"
        "See issues/2026-09-13-cs-ui-deploy-ships-stale-dist-no-build-step/\n"
        "and the ``refresh-recalls-ui`` precedent in the same Makefile for the "
        "same reason (an earlier target that redeployed a UI without rebuilding\n"
        "it)."
    )

    # 2. The build command runs in the connected_services_ui module. A build
    #    step in some OTHER module (say the main cms_ui) does not refresh
    #    this stack's asset.
    build_cmd = build_matches[0]
    build_offset = body.index(build_cmd)
    # Look backwards from the build command for a ``cd ... connected_services_ui``.
    preamble = body[:build_offset]
    assert _UI_MODULE_REL in preamble, (
        f"Target {target!r} has a {build_cmd!r} line, but the preceding "
        f"recipe does not ``cd`` into ``{_UI_MODULE_REL}``. The build must run "
        "in the CS UI module — building the main cms_ui or something else "
        "leaves the asset ``dist/`` stale.\n"
        "\n"
        f"Fix: write the build line as\n"
        f"    @cd $(CURDIR)/../{_UI_MODULE_REL} && {build_cmd}"
    )

    # 3. The build runs BEFORE the first ``cdk synth``/``cdk deploy`` call. A
    #    build that follows the deploy is worse than useless — it exits 0 and
    #    pretends the deploy was fine.
    cdk_match = re.search(r"\bcdk\s+(?:synth|deploy)\b", body)
    assert cdk_match, (
        f"internal: discovery said {target!r} invokes cdk but the body "
        "did not match — the regex got out of sync with discovery"
    )
    assert build_offset < cdk_match.start(), (
        f"Target {target!r} runs its frontend build AFTER the ``cdk`` call. "
        "That is strictly worse than having no build step — the operator sees "
        "a build run on the console and assumes the deploy carried a fresh "
        "bundle, while CDK actually uploaded the stale ``dist/`` that existed "
        "before the build.\n"
        f"\n"
        f"  build at offset {build_offset}, cdk at offset {cdk_match.start()}\n"
        "\n"
        "Move the build line to run BEFORE the cdk invocation."
    )


# ---------------------------------------------------------------------------
# Regression pin for the originating defect
# ---------------------------------------------------------------------------


def test_regression_pin_deploy_connected_services_builds_frontend() -> None:
    """Named explicitly for the 2026-09-12 incident: the deploy target shipped
    a 5-day-old bundle.

    The parametrized loop above would also pass if someone deleted the stack's
    ``Source.asset(.../dist)`` reference (which would 'fix' the test by removing
    the feature). This one fails independently if the deploy target loses its
    build step, so the regression is pinned by name.
    """
    makefile_text = _read(_MAKEFILE)
    hits = _targets_that_cdk_the_cs_ui_stack(makefile_text)
    assert "deploy-connected-services" in hits, (
        "``deploy-connected-services`` is no longer a Makefile target that "
        "cdk-deploys the CS UI stack. If the deploy path was intentionally "
        "renamed, update this pin — otherwise this is the originating defect "
        "regressing."
    )
    body = hits["deploy-connected-services"]
    assert any(cmd in body for cmd in _BUILD_CMDS), (
        "``deploy-connected-services`` no longer runs a frontend build before "
        "``cdk deploy``. This is the exact defect recorded in "
        "issues/2026-09-13-cs-ui-deploy-ships-stale-dist-no-build-step/: the "
        "stack reads a gitignored ``dist/`` as a CDK asset, so skipping the "
        "build publishes whichever bundle happens to be on the operator's "
        "disk."
    )
