"""Offline tests for ``test_clean_deploy.find_retired_records`` (S7b; spec
2026-12-07-retire-cms-fleet-model D10). Fake tables, no AWS.

``tests/e2e/conftest.py`` skips this directory unless ``CMS_E2E_ENDPOINT`` is set, so run with
``--noconftest``: ``pytest --noconftest tests/e2e/test_clean_deploy_retired_records.py``.
"""
from __future__ import annotations

import os
import sys
from typing import Any, Dict, List

sys.path.insert(0, os.path.dirname(__file__))

from test_clean_deploy import find_retired_records  # noqa: E402


class FakeTable:
    """Serves ``items`` in pages of ``page_size``; records every scan's kwargs."""

    def __init__(self, items: List[Dict[str, Any]], page_size: int = 2) -> None:
        self.items = items
        self.page_size = page_size
        self.calls: List[Dict[str, Any]] = []

    def scan(self, **kwargs: Any) -> Dict[str, Any]:
        self.calls.append(kwargs)
        start = int(kwargs.get("ExclusiveStartKey", {}).get("i", 0))
        end = start + self.page_size
        resp: Dict[str, Any] = {"Items": self.items[start:end]}
        if end < len(self.items):
            resp["LastEvaluatedKey"] = {"i": end}
        return resp


MERIDIAN_DECODER = [
    {"pk": "DECODER#meridian-aurora-ev#1", "sk": "CURRENT_BUILD"},
    {"pk": "DECODER#meridian-aurora-ev#1", "sk": "SIGNAL#1"},
    {"pk": "DECODER#meridian-terra-ice#1", "sk": "CURRENT_BUILD"},
]
MERIDIAN_MODELS = [
    {"pk": "MODEL#Meridian-Aurora#1", "sk": "MODEL#Meridian-Aurora", "modelManifestName": "Meridian-Aurora"},
    {"pk": "MODEL#Meridian-Terra#1", "sk": "MODEL#Meridian-Terra", "modelManifestName": "Meridian-Terra"},
]


def test_empty_when_only_meridian_records() -> None:
    assert find_retired_records(FakeTable(MERIDIAN_DECODER), FakeTable(MERIDIAN_MODELS)) == []


def test_empty_tables() -> None:
    assert find_retired_records(FakeTable([]), FakeTable([])) == []


def test_finds_retired_records_on_last_page() -> None:
    decoder = FakeTable(MERIDIAN_DECODER + [{"pk": "DECODER#cms-fleet-baseline#1", "sk": "CURRENT_BUILD"}])
    models = FakeTable(MERIDIAN_MODELS + [
        {"pk": "MODEL#CMS-FLEET-MODEL#1", "sk": "MODEL#CMS-FLEET-MODEL", "modelManifestName": "CMS-FLEET-MODEL"},
    ])
    found = find_retired_records(decoder, models)
    assert found == [
        "decoder-manifest pk='DECODER#cms-fleet-baseline#1' sk='CURRENT_BUILD'",
        "model-manifest pk='MODEL#CMS-FLEET-MODEL#1' sk='MODEL#CMS-FLEET-MODEL'",
    ]
    assert len(decoder.calls) == 2 and len(models.calls) == 2  # followed LastEvaluatedKey


def test_prefix_is_exact() -> None:
    # "DECODER#cms-fleetwise..." is not a cms-fleet-* record; the prefix must start the pk.
    decoder = FakeTable([{"pk": "DECODER#cms-fleetwise#1", "sk": "CURRENT_BUILD"},
                         {"pk": "X#DECODER#cms-fleet-a", "sk": "s"}])
    assert find_retired_records(decoder, FakeTable([])) == []


def test_every_scan_is_consistent_read() -> None:
    decoder, models = FakeTable(MERIDIAN_DECODER, page_size=1), FakeTable(MERIDIAN_MODELS, page_size=1)
    find_retired_records(decoder, models)
    assert decoder.calls and models.calls
    assert all(c.get("ConsistentRead") is True for c in decoder.calls + models.calls)
