"""No seeder re-creates the seven retired ``cms-safety-*`` campaign templates.

Critical events 2b T8.3 (spec ``.kiro/specs/2026-12-10-critical-events-stage-2``, decision 202) deleted them from the
campaigns table. ``seed_decoder_and_campaign.py`` (``make seed-fleetwise-templates``, run by every clean deploy) used
to list them in ``EXTRA_TEMPLATES``, so a re-seed brought them back (prompt 439).

``seed_event_catalog.py`` keeps its ``scheme_name`` values (the spec keeps the catalog rows), so it is the one script
allowed to name ``cms-safety-*``. Comments are not code and are not checked.
"""
from __future__ import annotations

import ast
import glob
import importlib
import os
import sys
from unittest.mock import MagicMock

import pytest

_SCRIPTS_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

PREFIX = 'cms-safety-'
# The event catalog keeps scheme_name rows (spec "The seven cms-safety-* templates"); not a campaign writer.
ALLOWED = {'seed_event_catalog.py'}


def _safety_literals(path: str) -> list:
    with open(path, encoding='utf-8') as fh:
        tree = ast.parse(fh.read(), filename=path)
    return sorted({n.value for n in ast.walk(tree)
                   if isinstance(n, ast.Constant) and isinstance(n.value, str) and PREFIX in n.value})


@pytest.fixture()
def seed_mod():
    """Import seed_decoder_and_campaign with boto3 replaced (no AWS calls)."""
    with pytest.MonkeyPatch.context() as mp:
        mp.setitem(sys.modules, 'boto3', MagicMock())
        sys.modules.pop('seed_decoder_and_campaign', None)
        mod = importlib.import_module('seed_decoder_and_campaign')
    yield mod
    sys.modules.pop('seed_decoder_and_campaign', None)


def test_extra_templates_name_no_safety_template(seed_mod):
    names = [t['name'] for t in seed_mod.EXTRA_TEMPLATES]
    assert not [n for n in names if n.startswith(PREFIX)], names
    # The templates that stay are still seeded.
    assert {'cms-fleet-gps-10s', 'cms-fleet-telemetry-60s', 'uds-dtc-polling'} <= set(names), names


def test_seed_extra_templates_writes_no_safety_row(seed_mod, monkeypatch):
    """What the seeder writes, not just the list: run it against a fake table and a one-signal catalog."""
    puts = []

    class _Table:
        def put_item(self, *, Item, **_kw):
            puts.append(Item)

        def scan(self, **_kw):
            return {'Items': [{'signal_id': 1, 'status': 'active', 'fqn': 'Vehicle.Speed'}]}

    monkeypatch.setattr(seed_mod, 'dynamodb', MagicMock(Table=lambda _name: _Table()))
    seed_mod.seed_extra_templates()
    written = [p['campaignId'] for p in puts]
    assert written, 'the seeder wrote nothing; the fake catalog no longer matches its read'
    assert not [w for w in written if w.startswith(PREFIX)], written


def test_no_script_names_a_safety_template():
    hits = {}
    for path in sorted(glob.glob(os.path.join(_SCRIPTS_DIR, '*.py')) + glob.glob(os.path.join(_SCRIPTS_DIR, '_lib', '*.py'))):
        if os.path.basename(path) in ALLOWED:
            continue
        found = _safety_literals(path)
        if found:
            hits[os.path.relpath(path, _SCRIPTS_DIR)] = found
    assert not hits, hits
