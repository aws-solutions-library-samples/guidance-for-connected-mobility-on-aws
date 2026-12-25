"""
T1.6 parity test — RED until both T2.1 (writer) and T2.2 (reader) are complete.

Pins that writer SECRET_FIELDS == reader _SECRET_FIELDS.
Reads the writer module by path (ast.parse, no import) so the two share no import path.
"""
import ast
import os
import sys
import pathlib

import pytest

# Reader lives one directory above this test file
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from vehicle_cert_fetch import _SECRET_FIELDS as _READER_FIELDS  # noqa: E402

# Compute writer path relative to the worktree root.
# This test lives at: services/_shared/tests/test_vehicle_cert_field_parity.py
# Worktree root is 3 parents up.
_WORKTREE = pathlib.Path(__file__).resolve().parents[3]
_WRITER_PATH = (
    _WORKTREE
    / "modules"
    / "cms_ui"
    / "source"
    / "handlers"
    / "main_api"
    / "vehicle_cert_store.py"
)


def _extract_top_level_assignment(source: str, name: str):
    """Parse Python source and return the value of the first top-level `name = ...`."""
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == name:
                    return ast.literal_eval(node.value)
    raise ValueError(f"Top-level assignment {name!r} not found in source")


def test_secret_fields_parity():
    """Writer SECRET_FIELDS must equal reader _SECRET_FIELDS (field order ignored)."""
    # FileNotFoundError here means T2.1 hasn't written the writer module yet — expected red
    source = _WRITER_PATH.read_text()
    writer_fields = _extract_top_level_assignment(source, "SECRET_FIELDS")
    assert sorted(writer_fields) == sorted(_READER_FIELDS), (
        f"Writer SECRET_FIELDS {sorted(writer_fields)!r} "
        f"!= reader _SECRET_FIELDS {sorted(_READER_FIELDS)!r}"
    )
