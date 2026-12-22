# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Pins the set of vsa-<stage>-avx-* table names CMS's main_api role can read.

The ``MainApiAvxTablesRead`` statement in the managed ``MainApiTablePolicy``
lists the four AVX tables and their by_fleet/by_vin indexes by name.  Since the
grant was narrowed from ``table/*`` (issue 2026-10-05-main-api-table-grant,
live check confirmed ``table/*`` covers the index lookups), a table name change
in ``ui_stack.py`` silently removes its read access; this test catches that by
checking the grant against a checked-in set derived from AVX's source
(``infrastructure/lib/vsa-tier2-stack.ts``, commit 6b6bfd25).

Two halves:

  * the literal half always runs and asserts the exact set of names in the grant;
  * the cross-repo half reads AVX's ``vsa-tier2-stack.ts``, extracts ``tableName:``
    values matching the ``vsa-${stage}-avx-*`` pattern, and verifies every
    CMS-granted name appears there.  It uses the same ``_avx_root()`` default as
    ``MA/test_fi_action_queue_storage_pin.py``:  ``AVX_REPO`` or
    ``~/guidance-for-connected-vehicle-experience-on-aws``.  Without the AVX repo
    the cross-repo half skips, and the live test (``test_fi_action_queue_live.py``)
    still exercises the real tables.

Run (from ``deployment/``)::

    ../.venv/bin/python -m pytest stacks/tests/test_ui_stack_avx_table_names.py -v
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
_DEPLOYMENT = _HERE.parent.parent
for _dir in (str(_DEPLOYMENT), str(_HERE.parent)):
    if _dir not in sys.path:
        sys.path.insert(0, _dir)

_STAGE = "staging"
_ACCOUNT = "123456789012"
_REGION = "us-west-2"
_UI_STACK = f"cms-{_STAGE}-ui"

# Synth needs the frontend build asset, as test_ui_stack_fi_action_queue.py does.
if not (_DEPLOYMENT.parent / "modules/cms_ui/source/frontend/build").is_dir():
    pytest.skip(
        "synth needs modules/cms_ui/source/frontend/build (yarn build)",
        allow_module_level=True,
    )


def _avx_root() -> Path | None:
    """Return the AVX repo root, or None when it is not available."""
    for candidate in (
        os.environ.get("AVX_REPO"),
        str(Path.home() / "guidance-for-connected-vehicle-experience-on-aws"),
    ):
        if candidate and (Path(candidate) / "infrastructure/lib/vsa-tier2-stack.ts").is_file():
            return Path(candidate)
    return None


AVX = _avx_root()
needs_avx = pytest.mark.skipif(AVX is None, reason="AVX repo not available (set AVX_REPO)")


def _synth(env_overrides: dict | None = None) -> dict:
    from aws_cdk import App, Environment
    from stacks.ui_stack import UIStack  # noqa: PLC0415

    overrides = {
        "DEPLOYMENT_STAGE": _STAGE,
        "DRIVER_SELF_GUARD_ENABLED": "true",
        "AVX_API_ENDPOINT": None,
    }
    overrides.update(env_overrides or {})
    saved = {k: os.environ.get(k) for k in overrides}
    for key, value in overrides.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
    try:
        app = App(context={})
        UIStack(app, _UI_STACK, env=Environment(account=_ACCOUNT, region=_REGION))
        return json.loads(json.dumps(app.synth().get_stack_by_name(_UI_STACK).template))
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _resolve(node: object) -> str:
    if isinstance(node, str):
        return node
    if isinstance(node, dict) and "Fn::Join" in node:
        sep, parts = node["Fn::Join"]
        return sep.join(_resolve(p) for p in parts)
    if isinstance(node, dict) and node == {"Ref": "AWS::Partition"}:
        return "aws"
    return json.dumps(node)


def _avx_table_names_from_grant(template: dict) -> frozenset[str]:
    """Return vsa-{stage}-avx-* table names (not index paths) from MainApiAvxTablesRead."""
    prefix = f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/vsa-{_STAGE}-avx-"
    names: set[str] = set()
    for r in template["Resources"].values():
        if r.get("Type") != "AWS::IAM::ManagedPolicy":
            continue
        for stmt in r["Properties"].get("PolicyDocument", {}).get("Statement", []):
            if stmt.get("Sid") != "MainApiAvxTablesRead":
                continue
            resources = stmt.get("Resource", [])
            if isinstance(resources, str):
                resources = [resources]
            for res in resources:
                resolved = _resolve(res)
                if resolved.startswith(prefix) and "/index/" not in resolved:
                    names.add(resolved.split(":table/")[1])
    return frozenset(names)


# Checked-in copy of AVX table names CMS's main_api role is granted read access to.
# Source: infrastructure/lib/vsa-tier2-stack.ts, AVX commit 6b6bfd25.
_CMS_AVX_TABLE_NAMES: frozenset[str] = frozenset({
    f"vsa-{_STAGE}-avx-findings",
    f"vsa-{_STAGE}-avx-actions",
    f"vsa-{_STAGE}-avx-agent-runs",
    f"vsa-{_STAGE}-avx-approval-rules",
})


@pytest.fixture(scope="module")
def configured() -> dict:
    return _synth()


def test_avx_table_names_in_grant(configured: dict) -> None:
    """``MainApiAvxTablesRead`` grants exactly the four checked-in AVX table names.

    A table name change in ``ui_stack.py`` (``_main_api_avx_arns``) silently
    removes that table from the grant; this assertion catches it immediately.
    """
    assert _avx_table_names_from_grant(configured) == _CMS_AVX_TABLE_NAMES, (
        "The set of vsa-{stage}-avx-* table names in MainApiAvxTablesRead does not "
        "match the checked-in set (source: infrastructure/lib/vsa-tier2-stack.ts, "
        "commit 6b6bfd25).  Update _CMS_AVX_TABLE_NAMES or fix the name in "
        "_main_api_avx_arns in ui_stack.py."
    )


@needs_avx
def test_avx_table_names_match_avx_source() -> None:
    """Every CMS-granted AVX table name corresponds to a ``tableName:`` in AVX's source.

    Source: infrastructure/lib/vsa-tier2-stack.ts, AVX commit 6b6bfd25.
    """
    assert AVX is not None  # satisfies the type checker; covered by needs_avx skipif
    ts = (AVX / "infrastructure/lib/vsa-tier2-stack.ts").read_text()
    # Extract tableName: `vsa-${stage}-avx-*` patterns (template-literal TS syntax).
    avx_suffixes = re.findall(r"tableName:\s*`vsa-\$\{stage\}-(avx-[^`]+)`", ts)
    avx_names_at_stage = frozenset(f"vsa-{_STAGE}-{s}" for s in avx_suffixes)
    unknown = _CMS_AVX_TABLE_NAMES - avx_names_at_stage
    assert not unknown, (
        f"CMS grants table names absent from AVX source "
        f"(infrastructure/lib/vsa-tier2-stack.ts, commit 6b6bfd25): "
        f"{sorted(unknown)}"
    )
