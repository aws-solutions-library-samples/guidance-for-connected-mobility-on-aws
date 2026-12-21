"""Offline tests: the e2e trip test stops the simulation it starts (issue 2026-12-16-e2e-never-stops-its-simulation).

Each ``tests_e2e`` run started a simulation and nothing stopped it, so its Fargate sim task kept running and the next
teardown hit ``ClusterContainsTasksException``. These tests fake the simulation API; no AWS.

``tests/e2e/conftest.py`` skips this directory unless ``CMS_E2E_ENDPOINT`` is set, so run with ``--noconftest``:
``pytest --noconftest tests/e2e/test_clean_deploy_stops_simulation.py``.

MUTANTS (each caught here): the stop call removed; the stop moved out of ``finally`` (after the trip wait); a failed
stop no longer fails the test; the admin user deleted before the stop; ``_trigger_simulation`` no longer deleting the
user when the start is refused; 404 treated as a failure.
"""
from __future__ import annotations

import os
import sys
from typing import Any, Dict, List

import pytest

sys.path.insert(0, os.path.dirname(__file__))

import test_clean_deploy as tcd  # noqa: E402


class FakeResp:
    def __init__(self, status: int, body: Any = None, text: str = "") -> None:
        self.status_code = status
        self._body = body if body is not None else {}
        self.text = text

    def json(self) -> Any:
        return self._body


@pytest.fixture
def events(monkeypatch) -> List[Any]:
    log: List[Any] = []

    def fake_trigger(region: str, stage: str, run_id: str) -> Dict[str, Any]:
        log.append("start")
        return {"simulation_id": "sim/1", "_vehicle_id": "MRDNE2E1", "_sim_api_url": "https://sim.example",
                "_token": "tok", "_cleanup": lambda: log.append("cleanup")}

    monkeypatch.setattr(tcd, "_trigger_simulation", fake_trigger)
    return log


def _stop_api(monkeypatch, log: List[Any], status: int) -> None:
    def fake_post(url: str, headers: Dict[str, str], timeout: int, **_: Any) -> FakeResp:
        log.append(("stop", url, headers.get("Authorization")))
        return FakeResp(status, text="boom")
    monkeypatch.setattr(tcd.requests, "post", fake_post)


def test_stops_after_a_trip(monkeypatch, events):
    monkeypatch.setattr(tcd, "_await_trip", lambda *a: events.append("trip"))
    _stop_api(monkeypatch, events, 200)
    tcd.test_trip_materializes("ap-northeast-1", "test", "run1")
    assert events == ["start", "trip", ("stop", "https://sim.example/api/simulation/stop/sim%2F1", "tok"), "cleanup"]


def test_stops_when_no_trip_materializes(monkeypatch, events):
    def no_trip(*a: Any) -> None:
        events.append("trip")
        raise AssertionError("No trip row materialized")
    monkeypatch.setattr(tcd, "_await_trip", no_trip)
    _stop_api(monkeypatch, events, 200)
    with pytest.raises(AssertionError, match="No trip row"):
        tcd.test_trip_materializes("ap-northeast-1", "test", "run1")
    assert [e[0] if isinstance(e, tuple) else e for e in events] == ["start", "trip", "stop", "cleanup"]


def test_a_failed_stop_fails_the_test(monkeypatch, events):
    monkeypatch.setattr(tcd, "_await_trip", lambda *a: None)
    _stop_api(monkeypatch, events, 500)
    with pytest.raises(AssertionError, match="was not stopped"):
        tcd.test_trip_materializes("ap-northeast-1", "test", "run1")
    assert events[-1] == "cleanup"


def test_stop_404_means_already_gone(monkeypatch):
    _stop_api(monkeypatch, [], 404)
    assert tcd._stop_simulation("https://sim.example", "s1", "tok") is None


def test_refused_start_deletes_the_admin_user(monkeypatch):
    deleted: List[str] = []
    monkeypatch.setattr(tcd, "_stack_outputs", lambda region, name: {
        "SimulationApiUrl": "https://sim.example/", "APIEndpoint": "https://api.example/"})
    monkeypatch.setattr(tcd, "_temporary_admin_token", lambda *a: ("tok", lambda: deleted.append("user")))

    class FakeDdb:
        def scan(self, **_: Any) -> Dict[str, Any]:
            return {"Items": [{"vehicleId": {"S": "v1"}, "fleetId": {"S": "f1"}}]}
    monkeypatch.setattr(tcd.boto3, "client", lambda *a, **k: FakeDdb())

    def fake_post(url: str, **_: Any) -> FakeResp:
        return FakeResp(201) if url.endswith("/api/v1/vehicles") else FakeResp(503, text="no_free_can_bus")
    monkeypatch.setattr(tcd.requests, "post", fake_post)
    with pytest.raises(AssertionError, match="HTTP 503"):
        tcd._trigger_simulation("ap-northeast-1", "test", "run1")
    assert deleted == ["user"]


def test_successful_start_keeps_the_user_for_the_stop(monkeypatch):
    deleted: List[str] = []
    monkeypatch.setattr(tcd, "_stack_outputs", lambda region, name: {
        "SimulationApiUrl": "https://sim.example/", "APIEndpoint": "https://api.example/"})
    monkeypatch.setattr(tcd, "_temporary_admin_token", lambda *a: ("tok", lambda: deleted.append("user")))

    class FakeDdb:
        def scan(self, **_: Any) -> Dict[str, Any]:
            return {"Items": [{"vehicleId": {"S": "v1"}, "fleetId": {"S": "f1"}}]}
    monkeypatch.setattr(tcd.boto3, "client", lambda *a, **k: FakeDdb())
    monkeypatch.setattr(tcd.requests, "post", lambda url, **_: FakeResp(
        201 if url.endswith("/api/v1/vehicles") else 200, {"simulation_id": "s1"}))
    body = tcd._trigger_simulation("ap-northeast-1", "test", "run1")
    assert deleted == []
    assert body["_token"] == "tok" and body["_sim_api_url"] == "https://sim.example"
    body["_cleanup"]()
    assert deleted == ["user"]
