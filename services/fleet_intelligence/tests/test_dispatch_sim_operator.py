"""Small dispatch tests for the sim-operator-return fleetIntelligenceTask (spec D5).

Two checks only:
  - env absent → no DynamoDB call (the handler returns immediately)
  - two valid fleet IDs → the fleets table receives exactly two GetItem calls
"""
from __future__ import annotations

from unittest.mock import MagicMock, patch

import services.fleet_intelligence.index as _idx


def test_env_absent_no_table_call(monkeypatch):
    """When SIM_OPERATOR_FLEET_IDS is absent the handler makes no DynamoDB call."""
    monkeypatch.delenv("SIM_OPERATOR_FLEET_IDS", raising=False)

    mock_table_fn = MagicMock()
    with patch.object(_idx, "_table", mock_table_fn):
        result = _idx.handler({"fleetIntelligenceTask": "sim-operator-return"}, None)

    assert mock_table_fn.call_count == 0, "no table call expected when env is absent"
    assert result.get("status") == "skipped"


def test_two_fleet_ids_two_get_items(monkeypatch):
    """Two valid fleet IDs → the fleets table gets exactly two GetItem calls."""
    monkeypatch.setenv("SIM_OPERATOR_FLEET_IDS", "flt-alpha-001,flt-beta-002")
    monkeypatch.setenv("FLEETS_TABLE_NAME", "fake-fleets")
    monkeypatch.setenv("GROUNDINGS_TABLE_NAME", "fake-groundings")

    get_item_keys: list = []
    fleet_table_mock = MagicMock()
    fleet_table_mock.get_item.side_effect = (
        lambda *, Key, **kw: (get_item_keys.append(Key), {})[1]
    )

    def _fake_table(name: str) -> MagicMock:
        if "fleet" in str(name).lower():
            return fleet_table_mock
        return MagicMock()

    with patch.object(_idx, "_table", _fake_table):
        _idx.handler({"fleetIntelligenceTask": "sim-operator-return"}, None)

    assert len(get_item_keys) == 2, f"expected 2 GetItem calls, got {get_item_keys}"
    ids_fetched = {k["fleetId"] for k in get_item_keys}
    assert ids_fetched == {"flt-alpha-001", "flt-beta-002"}
