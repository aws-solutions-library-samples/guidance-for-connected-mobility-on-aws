"""``live_check.check_safety`` against fakes (prompt 290): the Safety parity rule itself, not the stage.

The tile counts geofence episodes only on its "Geofence" line, open only (geofencing D12); the
episodes route lists both kinds and marks fence episodes ``family: "geofence"``. The check must
compare like with like.
"""
from __future__ import annotations

import live_check as lc


class _Table:
    def scan(self, **kw):
        return {"Count": 0}


class _Boto:
    def resource(self, name, region_name=None):
        assert name == "dynamodb"
        return self

    def Table(self, name):  # noqa: N802 (boto3's name)
        return _Table()


class _Api:
    override = None

    def __init__(self, all_eps, open_eps, truncated=(), status=200, open_status=None, count_off=0):
        self.bodies = {"all": all_eps, "open": open_eps}
        self.truncated, self.status = truncated, status  # truncated: the kinds ("all"/"open") cut short
        self.open_status, self.count_off = open_status, count_off

    def cs_get(self, user, path, route=None):
        kind = "all" if path.endswith("status=all") else "open"
        eps = self.bodies[kind]
        status = self.open_status if kind == "open" and self.open_status is not None else self.status
        return status, {"episodes": eps, "count": len(eps) + self.count_off, "truncated": kind in self.truncated}, 0.0


ENV = {"CRITICAL_EVENTS_TABLE_NAME": "t"}
P0, FENCE = {"status": "CLEARED"}, {"status": "CLEARED", "family": "geofence"}
P0_OPEN, FENCE_OPEN = {"status": "OPEN"}, {"status": "OPEN", "family": "geofence"}


def _body(headline, open_now, geofence):
    return {"tiles": [{"id": "safety", "headline": {"value": headline},
                       "supporting": [{"label": "Open now", "value": open_now},
                                      {"label": "Alerted (sent to the driver's assistant)", "value": 0},
                                      {"label": "Geofence", "value": geofence}]}]}


def test_fence_episodes_are_left_out_of_the_headline_and_open_now():
    # Staging 2026-12-14: 11 P0 + 6 fence episodes in the window; tile 11. Was a FAIL (11 vs 17).
    api = _Api([P0] * 11 + [FENCE] * 6, [])
    out = lc.check_safety(api, _body(11, 0, 0), _Boto(), ENV)
    assert out["status"] == lc.PASS, out
    assert (out["route_count"], out["route_fence_count"]) == (11, 6)


def test_headline_counting_fence_episodes_fails():
    api = _Api([P0] * 11 + [FENCE] * 6, [])
    assert lc.check_safety(api, _body(17, 0, 0), _Boto(), ENV)["status"] == lc.FAIL


def test_open_now_and_geofence_line_are_each_compared():
    api = _Api([P0_OPEN, FENCE_OPEN, FENCE_OPEN], [P0_OPEN, FENCE_OPEN, FENCE_OPEN])
    assert lc.check_safety(api, _body(1, 1, 2), _Boto(), ENV)["status"] == lc.PASS
    assert lc.check_safety(api, _body(1, 3, 2), _Boto(), ENV)["status"] == lc.FAIL  # open counted fences
    assert lc.check_safety(api, _body(1, 1, 0), _Boto(), ENV)["status"] == lc.FAIL  # geofence line wrong


def test_either_truncated_route_call_fails():
    for kind in ("all", "open"):
        api = _Api([P0], [], truncated=(kind,))
        assert lc.check_safety(api, _body(1, 0, 0), _Boto(), ENV)["status"] == lc.FAIL, kind


def test_nothing_anywhere_is_skipped_not_passed():
    out = lc.check_safety(_Api([], []), _body(0, 0, 0), _Boto(), ENV)
    assert out["status"] == lc.SKIPPED


def test_only_an_open_fence_is_still_judged():
    api = _Api([], [FENCE_OPEN])
    assert lc.check_safety(api, _body(0, 0, 1), _Boto(), ENV)["status"] == lc.PASS
    assert lc.check_safety(api, _body(0, 0, 0), _Boto(), ENV)["status"] == lc.FAIL


def test_route_error_fails():
    assert lc.check_safety(_Api([], [], status=500), _body(0, 0, 0), _Boto(), ENV)["status"] == lc.FAIL


def test_open_call_failing_fails():
    api = _Api([P0], [], open_status=500)
    assert lc.check_safety(api, _body(1, 0, 0), _Boto(), ENV)["status"] == lc.FAIL


def test_count_disagreeing_with_the_list_fails():
    api = _Api([P0], [], count_off=1)
    assert lc.check_safety(api, _body(1, 0, 0), _Boto(), ENV)["status"] == lc.FAIL
