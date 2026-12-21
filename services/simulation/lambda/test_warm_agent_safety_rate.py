"""A run on a car whose agent already runs keeps the request's safety rate in either spelling.

issues/2026-12-15-warm-agent-drops-snake-safety-rate/

`_start` hands a warm agent's run straight to `_write_trip_intent` (no
`_sidecar_trip_config`), and the writer read only camelCase `safetyRate`. A request with
the README's snake_case `safety_rate: 0` wrote no `safetyRate`, so the sidecar drove at
its default rate and raised forced safety events (prompt 340, run `96ef684f`).

Run from services/simulation/lambda:
    ../../../deployment/.venv/bin/python -m pytest -q test_warm_agent_safety_rate.py
"""
from __future__ import annotations

from decimal import Decimal
from unittest.mock import MagicMock

import pytest

import test_start_home_location as hl

sl = hl.sl
RUN = hl.RUN


_ORIGINAL_WRITER = sl._write_trip_intent   # before any test's monkeypatch


def _start_warm(monkeypatch, request):
    """Run a warm-agent `_start` with the real `_write_trip_intent` writing to a mock table."""
    hl._wire(monkeypatch, vehicle=hl._vehicle(), running=hl.AGENT)
    table = MagicMock()

    def _real_writer(**kw):
        original = sl.ddb.Table
        sl.ddb.Table = lambda name: table
        try:
            _ORIGINAL_WRITER(**kw)
        finally:
            sl.ddb.Table = original

    monkeypatch.setattr(sl, "_write_trip_intent", _real_writer)
    return sl._start(dict(request)), table


def _warm_intent(monkeypatch, request):
    """The tripIntent map the real `_write_trip_intent` writes for a warm-agent `_start`."""
    resp, table = _start_warm(monkeypatch, request)
    assert resp["statusCode"] == 200, resp
    assert table.update_item.call_count == 1, table.update_item.call_args_list
    return table.update_item.call_args.kwargs["ExpressionAttributeValues"][":i"]


@pytest.mark.parametrize("key", ["safety_rate", "safetyRate"])
@pytest.mark.parametrize("value, want", [(0, Decimal("0")), (0.35, Decimal("0.35"))])
def test_a_warm_agent_run_writes_the_asked_rate_in_either_spelling(monkeypatch, key, value, want):
    """Mutant: read only `safetyRate` in the writer (the snake_case cases fail)."""
    intent = _warm_intent(monkeypatch, dict(RUN, **{key: value}))
    assert intent["safetyRate"] == want


def test_camel_case_wins_when_both_are_set(monkeypatch):
    """Same precedence as `_sidecar_trip_config`. Mutant: prefer snake_case (fails)."""
    intent = _warm_intent(monkeypatch, dict(RUN, safety_rate=0.9, safetyRate=0))
    assert intent["safetyRate"] == Decimal("0")


def test_no_rate_asked_leaves_the_agent_default(monkeypatch):
    intent = _warm_intent(monkeypatch, dict(RUN))
    assert intent["safetyRate"] is None


def test_a_snake_case_rate_out_of_range_is_a_400(monkeypatch):
    """The snake_case value goes through the same bounds as camelCase, not around them."""
    resp, table = _start_warm(monkeypatch, dict(RUN, safety_rate=5))
    assert resp["statusCode"] == 400, resp
    assert table.update_item.call_count == 0
    assert "safetyRate" in resp["body"]
