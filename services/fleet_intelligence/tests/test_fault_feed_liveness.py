"""D9c: fault-feed liveness gate (spec 2026-11-02-fi-ground-book-return D9c).

Red phase: all tests here fail until the D9c implementation lands.

A. health_refresh.fault_group_views stamps ``faultSourceNewest`` (max lastSeen over
   ALL fault rows) on every faults view body — all, per-fleet, 16 shards — but NOT
   on summary, pm, or findings views.

B. health_source.override_blockers refuses ``fault_feed_not_live`` after the dataAsOf
   checks and before the stop-driving check when ``faultSourceNewest`` is:
     B1. missing from the view
     B2. unparseable (wrong format)
     B3. more than 2 days before the view's newest dataAsOf (gap = 3 → refuse)
   and passes when:
     B4. gap = 2 days exactly (not > 2 → pass)
   Gate ordering:
     B5. health_cache_unavailable fires before fault_feed_not_live (stale view)
     B6. fault_feed_not_live fires before current_stop_driving_fault
   Success path:
     B7. evidence dict includes faultSourceNewest

C. 409 through index.handler — body carries reason and message.
"""
from __future__ import annotations

import datetime
import json
from unittest.mock import patch

import pytest

from services.fleet_intelligence import health_refresh, health_source, lifecycle_cache
from services.fleet_intelligence.tests.test_groundings import (
    _VEHICLE_ID,
    _OPERATOR_CLAIMS,
    _import_handler,
    _fake_vehicles_table,
    _make_table_side_effect,
)
from services.fleet_intelligence.tests.test_groundings_fault_form import _GT, _VT
from services.fleet_intelligence.tests.test_rts_override import (
    _FAULT_CODE_A,
    _VIN,
    _FLEET_ID,
    _fresh_now,
    _fresh_view,
    _gfake_fault_only,
    _override_event,
    _recall_patch_no_block,
    _run,
)

# ---------------------------------------------------------------------------
# Helpers shared across sections
# ---------------------------------------------------------------------------

_SN = staticmethod(lifecycle_cache.scope_name)
_CT = "2026-10-09T12:00:00+00:00"


def _fault_row(vin="VIN001", fleet="flt-a", last_seen="2026-10-01"):
    return {
        "vin": vin, "code": "P0AA6", "fleetId": fleet,
        "firstSeen": "2026-09-01", "lastSeen": last_seen,
        "occurrences": 1, "severityBand": "attention",
        "system": "hv_battery", "componentId": None, "status": "open",
        "repairRef": None, "repairedOn": None,
        "catalogVersion": "1.0", "dataAsOf": "2026-10-09",
        "model": "Azimuth", "modelYear": 2024,
    }


def _today() -> str:
    return datetime.date.today().isoformat()


def _view_for_blockers(*, fault_source_newest=_today, data_as_of=None):
    """A minimally fresh view for override_blockers unit tests.

    ``fault_source_newest``: callable returning the value to set
    (or None to omit the field entirely), or a plain string.
    ``data_as_of``: defaults to today.
    """
    ct = (_fresh_now() - datetime.timedelta(hours=1)).isoformat()
    day = data_as_of or datetime.date.today().isoformat()
    items = [
        {"vin": "OTHER-VIN", "code": "P0A7F", "severityBand": "soon",
         "status": "open", "dataAsOf": day},
    ]
    view = {"computed_at": ct, "generation": "g7", "items": items}
    if fault_source_newest is not None:
        val = fault_source_newest() if callable(fault_source_newest) else fault_source_newest
        if val is not None:
            view["faultSourceNewest"] = val
    return view


def _fresh_view_without_fsn():
    """Fresh view with a current dataAsOf but NO faultSourceNewest field."""
    return _view_for_blockers(fault_source_newest=None)


def _fresh_view_with_fsn(days_before=0):
    """Fresh view with faultSourceNewest set ``days_before`` days before today."""
    today = datetime.date.today()
    fsn = (today - datetime.timedelta(days=days_before)).isoformat()
    return _view_for_blockers(fault_source_newest=fsn)


# ---------------------------------------------------------------------------
# A. health_refresh.fault_group_views — faultSourceNewest on every faults view
# ---------------------------------------------------------------------------


class TestFaultGroupViewsFaultSourceNewest:
    """A: fault_group_views stamps faultSourceNewest on every faults view."""

    def _fault_views(self, faults, summary=None):
        return health_refresh.fault_group_views(
            faults, summary or [], _CT, None, scope_name=_SN)

    def test_all_view_carries_max_last_seen(self):
        """The global faults view body has faultSourceNewest = max(lastSeen)."""
        faults = [
            _fault_row("V0001", last_seen="2026-10-05"),
            _fault_row("V0002", last_seen="2026-10-08"),  # newest
            _fault_row("V0003", last_seen="2026-09-30"),
        ]
        views = self._fault_views(faults)
        all_v = [v for v in views if v[1].get("dataset") == "faults"
                 and v[1].get("fleetId") is None and v[1].get("shard") is None]
        assert len(all_v) == 1
        assert all_v[0][2].get("faultSourceNewest") == "2026-10-08", (
            "all faults view must carry faultSourceNewest = max lastSeen; "
            f"got {all_v[0][2].get('faultSourceNewest')!r}"
        )

    def test_per_fleet_view_carries_max_last_seen(self):
        """Each per-fleet faults view also gets faultSourceNewest (same global max)."""
        faults = [
            _fault_row("V0001", "flt-a", last_seen="2026-10-05"),
            _fault_row("V0002", "flt-b", last_seen="2026-10-08"),
        ]
        views = self._fault_views(faults)
        fleet_faults = [v for v in views if v[1].get("dataset") == "faults"
                        and v[1].get("fleetId") is not None]
        assert fleet_faults, "expected at least one per-fleet faults view"
        for v in fleet_faults:
            assert v[2].get("faultSourceNewest") == "2026-10-08", (
                f"per-fleet faults view {v[1]} must carry faultSourceNewest; got {v[2]}"
            )

    def test_all_16_shard_views_carry_fault_source_newest(self):
        """All 16 shard views get faultSourceNewest."""
        faults = [_fault_row("V0001", last_seen="2026-10-07")]
        views = self._fault_views(faults)
        shards = [v for v in views if v[1].get("shard") is not None
                  and v[1].get("dataset") == "faults"]
        assert len(shards) == health_refresh.VIN_SHARDS, (
            f"expected {health_refresh.VIN_SHARDS} shards; got {len(shards)}"
        )
        for v in shards:
            assert v[2].get("faultSourceNewest") == "2026-10-07", (
                f"shard {v[1]['shard']} must carry faultSourceNewest; got {v[2]}"
            )

    def test_empty_faults_list_gives_none(self):
        """With no fault rows, faultSourceNewest must be None (not absent)."""
        views = self._fault_views([])
        all_v = [v for v in views if v[1].get("dataset") == "faults"
                 and v[1].get("fleetId") is None and v[1].get("shard") is None]
        assert len(all_v) == 1
        assert "faultSourceNewest" in all_v[0][2], (
            "faultSourceNewest must be present even when faults is empty"
        )
        assert all_v[0][2]["faultSourceNewest"] is None, (
            f"faultSourceNewest must be None for empty faults; got {all_v[0][2]['faultSourceNewest']!r}"
        )

    def test_summary_views_do_not_carry_fault_source_newest(self):
        """Summary views must NOT gain faultSourceNewest (spec: summary unchanged)."""
        faults = [_fault_row("V0001", last_seen="2026-10-07")]
        views = self._fault_views(faults)
        for v in views:
            if v[1].get("dataset") == "summary":
                assert "faultSourceNewest" not in v[2], (
                    f"summary view must NOT carry faultSourceNewest; got {v[2]}"
                )


# ---------------------------------------------------------------------------
# B. override_blockers unit tests
# ---------------------------------------------------------------------------

class TestOverrideBlockersFaultFeedNotLive:
    """B: override_blockers refuses fault_feed_not_live for stale/missing feed.

    Uses now_utc=None (real current time) so view dates (today) are consistent.
    """

    _VIN = _VIN
    _CODES = [_FAULT_CODE_A]

    def _call(self, view):
        return health_source.override_blockers(self._VIN, self._CODES, view)

    # B1: faultSourceNewest missing
    def test_missing_fault_source_newest_is_refused(self):
        """A view with no faultSourceNewest key → fault_feed_not_live."""
        reason, codes, evidence = self._call(_fresh_view_without_fsn())
        assert reason == "fault_feed_not_live", (
            f"missing faultSourceNewest must give fault_feed_not_live; got {reason!r}"
        )
        assert evidence is None, f"evidence must be None on refusal; got {evidence}"

    # B2: unparseable
    @pytest.mark.parametrize("bad", [
        "not-a-date", "10/09/2026", "2026-10-9", None, 20261009, "",
    ])
    def test_unparseable_fault_source_newest_is_refused(self, bad):
        """An unparseable faultSourceNewest → fault_feed_not_live."""
        view = _view_for_blockers(fault_source_newest=bad)
        # for None (the missing case), explicitly set to None string to distinguish
        if bad is None:
            view["faultSourceNewest"] = None  # present but None
        reason, codes, evidence = self._call(view)
        assert reason == "fault_feed_not_live", (
            f"unparseable {bad!r} must give fault_feed_not_live; got {reason!r}"
        )
        assert evidence is None

    # B3: gap 3 days → refuse
    def test_gap_3_days_is_refused(self):
        """faultSourceNewest 3 days before newest dataAsOf → fault_feed_not_live."""
        view = _fresh_view_with_fsn(days_before=3)
        reason, codes, evidence = self._call(view)
        assert reason == "fault_feed_not_live", (
            f"gap of 3 days must refuse; got {reason!r}"
        )
        assert evidence is None

    # B4: gap 2 days → pass
    def test_gap_2_days_passes(self):
        """faultSourceNewest 2 days before newest dataAsOf → passes (2 is not > 2)."""
        view = _fresh_view_with_fsn(days_before=2)
        reason, codes, evidence = self._call(view)
        assert reason is None, (
            f"gap of 2 days must pass; got reason={reason!r}. "
            "Mutant 'gap >= 2 refuses': uses >= instead of > → caught here."
        )
        assert isinstance(evidence, dict), f"evidence must be a dict; got {evidence!r}"

    # B5: ordering — stale fires before fault_feed_not_live
    def test_stale_view_gives_health_cache_unavailable_not_fault_feed(self):
        """Gate order: health_cache_unavailable fires first (before the feed check).

        A stale view (27h old) with no faultSourceNewest answers health_cache_unavailable,
        not fault_feed_not_live.  Mutation 'check feed before freshness': swaps order →
        would answer fault_feed_not_live → caught here.
        """
        ct = (_fresh_now() - datetime.timedelta(hours=27)).isoformat()
        stale = {
            "computed_at": ct, "generation": "g7",
            "items": [{"vin": "OTHER-VIN", "code": "P0A7F", "severityBand": "soon",
                       "status": "open", "dataAsOf": datetime.date.today().isoformat()}],
            # faultSourceNewest deliberately absent
        }
        reason, _, _ = self._call(stale)
        assert reason == "health_cache_unavailable", (
            f"stale view must give health_cache_unavailable, not {reason!r}"
        )

    # B6: ordering — fault_feed_not_live fires before current_stop_driving_fault
    def test_missing_feed_with_p0_gives_fault_feed_not_live_not_stop_driving(self):
        """Gate order: fault_feed_not_live fires before current_stop_driving_fault.

        A fresh view with an active p0 row for the VIN but no faultSourceNewest answers
        fault_feed_not_live, not current_stop_driving_fault.
        Mutation 'check stop-driving before feed': swaps order → caught here.
        """
        ct = (_fresh_now() - datetime.timedelta(hours=1)).isoformat()
        today = datetime.date.today().isoformat()
        view = {
            "computed_at": ct, "generation": "g7",
            "items": [
                {"vin": "OTHER-VIN", "code": "P0A7F", "severityBand": "soon",
                 "status": "open", "dataAsOf": today},
                {"vin": self._VIN, "code": _FAULT_CODE_A, "severityBand": "p0",
                 "status": "open", "dataAsOf": today},
            ],
            # no faultSourceNewest
        }
        reason, _, _ = self._call(view)
        assert reason == "fault_feed_not_live", (
            f"feed check must fire before stop-driving; got {reason!r}"
        )

    # B7: success — evidence includes faultSourceNewest
    def test_success_evidence_includes_fault_source_newest(self):
        """On the success path, evidence includes faultSourceNewest (spec D9c)."""
        today = datetime.date.today().isoformat()
        view = _view_for_blockers(fault_source_newest=today)
        reason, codes, evidence = self._call(view)
        assert reason is None, f"must succeed; got {reason!r}"
        assert isinstance(evidence, dict), f"evidence must be dict; got {evidence!r}"
        assert "faultSourceNewest" in evidence, (
            f"evidence must carry faultSourceNewest; got {evidence}"
        )
        assert evidence["faultSourceNewest"] == today, (
            f"evidence.faultSourceNewest must equal the view's value; got {evidence}"
        )

    def test_refusal_codes_empty_when_missing(self):
        """codes list is empty for fault_feed_not_live (no stop-driving codes to name)."""
        reason, codes, _ = self._call(_fresh_view_without_fsn())
        assert reason == "fault_feed_not_live"
        assert codes == [], f"codes must be [] for fault_feed_not_live; got {codes!r}"

    def test_refusal_codes_carry_date_when_gap_fires(self):
        """When gap > 2 fires, codes[0] carries the faultSourceNewest date string
        (used by groundings.py to include the date in the 409 message).

        Mutation 'no date in codes': returns [] for the gap case too → message
        says 'date unavailable' instead of naming the date → caught here.
        """
        today = datetime.date.today()
        fsn = (today - datetime.timedelta(days=3)).isoformat()
        view = _view_for_blockers(fault_source_newest=fsn)
        reason, codes, _ = self._call(view)
        assert reason == "fault_feed_not_live"
        assert codes == [fsn], (
            f"codes must carry [{fsn!r}] for the gap case; got {codes!r}"
        )


# ---------------------------------------------------------------------------
# C. 409 through index.handler
# ---------------------------------------------------------------------------

class TestHandlerFaultFeedNotLive:
    """C: the full handler path returns 409 fault_feed_not_live with a message."""

    def _run_with_view(self, monkeypatch, view):
        """Run the override handler with the given health view."""
        return _run(monkeypatch, _gfake_fault_only(), _fake_vehicles_table(), view)

    def test_missing_fault_source_newest_gives_409(self, monkeypatch):
        """Handler: 409 fault_feed_not_live when faultSourceNewest absent from view."""
        resp, gfake = self._run_with_view(monkeypatch, _fresh_view_without_fsn())
        assert resp["statusCode"] == 409, (
            f"missing faultSourceNewest must give 409; got {resp['statusCode']} {resp.get('body')}"
        )
        body = json.loads(resp["body"])
        assert body.get("reason") == "fault_feed_not_live", (
            f"reason must be fault_feed_not_live; got {body}"
        )
        assert "message" in body and body["message"], (
            f"body must have a non-empty message; got {body}"
        )
        assert not gfake.update_item.called, "update_item must not be called on refusal"

    def test_stale_feed_gives_409_with_date_in_message(self, monkeypatch):
        """Handler: 409 fault_feed_not_live when feed is 3 days old; message names the date."""
        today = datetime.date.today()
        fsn = (today - datetime.timedelta(days=3)).isoformat()
        view = _view_for_blockers(fault_source_newest=fsn)
        resp, gfake = self._run_with_view(monkeypatch, view)
        assert resp["statusCode"] == 409, (
            f"stale feed must give 409; got {resp['statusCode']} {resp.get('body')}"
        )
        body = json.loads(resp["body"])
        assert body.get("reason") == "fault_feed_not_live", (
            f"reason must be fault_feed_not_live; got {body}"
        )
        assert fsn in body.get("message", ""), (
            f"message must name the date {fsn!r}; got message={body.get('message')!r}. "
            "Mutation 'omit date from message': message says 'unavailable' for both cases "
            "→ the date check fails → caught here."
        )
        assert not gfake.update_item.called
