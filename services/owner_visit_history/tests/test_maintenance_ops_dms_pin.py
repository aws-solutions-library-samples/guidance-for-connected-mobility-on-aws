# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Cross-repo drift pin: ``visit.MAINTENANCE_OPS`` equals DMS's maintenance labor operations.

Issue ``issues/2026-12-08-maintenance-ops-empty``. DMS owns the labor-operations catalog
(``source/reference/labor_operations.json``); an operation with ``"maintenance": true`` is scheduled
maintenance. CMS keeps a copy in ``visit.MAINTENANCE_OPS`` because the writer Lambda can't read DMS's
repo at run time. This test reads DMS's file and fails when the two sets differ, so a DMS catalog change
that adds, drops or renames a maintenance op can't leave "service due" silently stuck or moving after
repairs.

The DMS repo is found the same way as ``modules/cms_ui/source/handlers/main_api/test_dms_contract_pin.py``:
``DMS_REPO_PATH``, else the sibling ``../guidance-for-dealer-management-system-on-aws/`` of this repo's
root. Without it the test skips, so a single-repo checkout still runs the suite; the exact-set pin in
``test_visit.py::test_maintenance_ops_pinned`` runs everywhere.
"""
from __future__ import annotations

import json
import os
import pathlib

import pytest

import services.owner_visit_history.visit as visit

_CATALOG = pathlib.Path("source/reference/labor_operations.json")


def _find_dms_repo() -> pathlib.Path | None:
    env_path = os.environ.get("DMS_REPO_PATH", "").strip()
    if env_path:
        p = pathlib.Path(env_path)
        return p if p.is_dir() else None  # an explicit path that doesn't exist skips
    # tests → owner_visit_history → services → repo root
    cms_root = pathlib.Path(__file__).resolve().parents[3]
    candidate = cms_root.parent / "guidance-for-dealer-management-system-on-aws"
    return candidate if candidate.is_dir() else None


_DMS_REPO = _find_dms_repo()


def _dms_maintenance_ops(catalog: dict) -> frozenset[str]:
    """Same rule as DMS ``repair_estimate.maintenance_operations``: ``maintenance`` is exactly True."""
    return frozenset(name for name, op in catalog["operations"].items() if op["maintenance"] is True)


@pytest.mark.skipif(
    _DMS_REPO is None,
    reason="DMS sibling repo not found; set DMS_REPO_PATH=<path to guidance-for-dealer-management-system-on-aws>",
)
def test_maintenance_ops_equal_dms_catalog():
    path = _DMS_REPO / _CATALOG
    if not path.is_file():
        pytest.fail(f"DMS catalog not found at {path}; it moved, so update this pin")
    catalog = json.loads(path.read_text(encoding="utf-8"))
    dms_ops = _dms_maintenance_ops(catalog)
    assert dms_ops, "DMS marks no maintenance operations; the catalog shape changed"
    assert visit.MAINTENANCE_OPS == dms_ops, (
        f"CMS-only: {sorted(visit.MAINTENANCE_OPS - dms_ops)}; DMS-only: {sorted(dms_ops - visit.MAINTENANCE_OPS)}"
    )


def test_dms_rule_reads_only_true():
    """The rule counts ``maintenance: true`` only (not truthy strings), as DMS's function does."""
    catalog = {"operations": {
        "A": {"maintenance": True}, "B": {"maintenance": False}, "C": {"maintenance": "true"},
    }}
    assert _dms_maintenance_ops(catalog) == frozenset({"A"})
