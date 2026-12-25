"""Safety tile: geofence episodes on their own line (spec 2026-12-12-geofencing D12, user Q2).

Task T2.3 (red), T3.8 (green). Without this, every car parked inside an `enter` fence keeps an OPEN
episode and the tile reads `action` all night (spec F16).

moto, not the FakeTable: the critical-events table is the real schema (PK vehicleId, SK episodeKey) and
moto honours the provider's FilterExpression and ProjectionExpression, so a projection that leaves out
`family` or `severity` miscounts here. Every Scan is forced to 2 items a page (``before-parameter-build``
hook) so a one-page read fails; the world stays under the provider's 10-page cap.

Contract pinned for T3.8:
  - ``safety.read`` counts keep their four keys, now over non-geofence episodes only, and gain
    ``geofence_open_now`` (OPEN geofence episodes, any age) and ``geofence_high_open_now`` (of those,
    `severity == "high"`). An episode is geofence when `family == "geofence"`; absent = stage 1/2.
  - ``thresholds.evaluate("safety", ...)``: an open `info` geofence episode never makes the tile
    `action`; an open `high` one does. A supporting entry whose label starts with "Geofence" carries the
    open count as its value and the high count in its label or unit ("Geofence: N open, M high").

Mutations (T3.8, mutation-record-g3-5.md):
  - let `info` geofence episodes make the tile `action`   -> test_open_info_geofence_episode_is_not_action
  - count geofence episodes in open_now                    -> test_provider_counts_geofence_on_its_own_line
  - drop `severity` from the projection                    -> test_provider_counts_geofence_on_its_own_line
"""
from __future__ import annotations

import datetime
import os
from decimal import Decimal

import boto3
import pytest
from moto import mock_aws

import thresholds
from providers import Clients, safety

UTC = datetime.timezone.utc
NOW = datetime.datetime(2026, 12, 12, 12, 0, 0, tzinfo=UTC)
NOW_MS = int(NOW.timestamp() * 1000)
H = 3600 * 1000
D = 24 * H
REGION = "us-west-2"
CE = "cms-test-critical-events"
VEHICLES = "cms-test-storage-vehicles"
ENV = {"CRITICAL_EVENTS_TABLE_NAME": CE, "VEHICLES_TABLE_NAME": VEHICLES}
SRC = {"kind": "ddb", "ref": CE, "owner": "CMS"}
FLEET_OF = {"car-a1": "fleet-a", "car-a2": "fleet-a", "car-b1": "fleet-b"}


def _ep(vid, subject, age_ms, *, status="OPEN", family=None, severity=None, notified=False):
    item = {"vehicleId": vid, "episodeKey": f"EP#{subject}#{NOW_MS - age_ms - 300}", "status": status,
            "detectedAt": Decimal(NOW_MS - age_ms), "notified": notified}
    if family:
        item["family"] = family
    if severity:
        item["severity"] = severity
    return item


def _world() -> list[dict]:
    gf = "gf-0000000000aa"
    return [
        # stage 1 P0 episode (no family): counted as today
        _ep("car-a1", "critical_event.tire_fast_leak", 1 * H, notified=True),
        # parked inside an `enter` fence: info, open, must not make the tile `action`
        _ep("car-a2", f"critical_event.geofence_enter@{gf}", 2 * H, family="geofence", severity="info"),
        # an old open info geofence episode: still counted as open (any age)
        _ep("car-b1", f"critical_event.geofence_dwell@{gf}", 3 * D, family="geofence", severity="info"),
        # tow-away notice: high, open
        _ep("car-b1", "critical_event.vehicle_moved", 3 * H, family="geofence", severity="high"),
        # speeding, high, closed: not open
        _ep("car-a1", f"critical_event.geofence_speed@{gf}", 4 * H, status="CLOSED", family="geofence",
            severity="high"),
        # markers and coverage never count
        {"vehicleId": "car-a2", "episodeKey": f"OPEN#critical_event.geofence_enter@{gf}", "status": "OPEN",
         "family": "geofence", "severity": "high", "detectedAt": Decimal(NOW_MS)},
        {"vehicleId": "car-a1", "episodeKey": "COV#critical_event.geofence_enter", "family": "geofence"},
    ]


@pytest.fixture
def res(_no_real_aws, monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    with mock_aws():
        c = boto3.client("dynamodb", region_name=REGION)
        c.create_table(TableName=CE, BillingMode="PAY_PER_REQUEST",
                       KeySchema=[{"AttributeName": "vehicleId", "KeyType": "HASH"},
                                  {"AttributeName": "episodeKey", "KeyType": "RANGE"}],
                       AttributeDefinitions=[{"AttributeName": "vehicleId", "AttributeType": "S"},
                                             {"AttributeName": "episodeKey", "AttributeType": "S"}])
        c.create_table(TableName=VEHICLES, BillingMode="PAY_PER_REQUEST",
                       KeySchema=[{"AttributeName": "vehicleId", "KeyType": "HASH"}],
                       AttributeDefinitions=[{"AttributeName": "vehicleId", "AttributeType": "S"}])
        r = boto3.resource("dynamodb", region_name=REGION)
        for vid, fid in FLEET_OF.items():
            r.Table(VEHICLES).put_item(Item={"vehicleId": vid, "fleetId": fid})
        for item in _world():
            r.Table(CE).put_item(Item=item)
        r.meta.client.meta.events.register(
            "before-parameter-build.dynamodb.Scan", lambda params, **_: params.setdefault("Limit", 2))
        yield r


@pytest.fixture
def rules(thresholds_doc):
    return thresholds.load(thresholds_doc)["tiles"]


def _counts(**over) -> dict:
    c = {"opened_24h": 0, "open_now": 0, "notified_24h": 0, "not_notified_24h": 0,
         "geofence_open_now": 0, "geofence_high_open_now": 0}
    c.update(over)
    return c


def _evaluate(rules, counts):
    import contract
    fig = contract.figures_ok("safety", source=SRC, computed_at=contract.iso(NOW), counts=counts)
    return thresholds.evaluate("safety", fig, rules["safety"], NOW)


# ── provider ──────────────────────────────────────────────────────────────────

def test_provider_counts_geofence_on_its_own_line(res):
    out = safety.read(ENV, Clients(ddb=res, s3=None), NOW)
    assert out["all"]["status"] == "ok", out["all"]
    assert out["all"]["counts"] == _counts(opened_24h=1, open_now=1, notified_24h=1,
                                           geofence_open_now=3, geofence_high_open_now=1)
    assert out["fleet-a"]["counts"] == _counts(opened_24h=1, open_now=1, notified_24h=1,
                                               geofence_open_now=1, geofence_high_open_now=0)
    assert out["fleet-b"]["counts"] == _counts(geofence_open_now=2, geofence_high_open_now=1)


def test_provider_without_geofence_episodes_reports_zero_geofence_counts(res):
    t = res.Table(CE)
    for item in _world():
        if item.get("family") == "geofence":
            t.delete_item(Key={"vehicleId": item["vehicleId"], "episodeKey": item["episodeKey"]})
    out = safety.read(ENV, Clients(ddb=res, s3=None), NOW)
    assert out["all"]["counts"] == _counts(opened_24h=1, open_now=1, notified_24h=1)


# ── state ─────────────────────────────────────────────────────────────────────

def test_open_info_geofence_episode_is_not_action(rules):
    assert _evaluate(rules, _counts(geofence_open_now=5))["state"] != "action"


def test_open_high_geofence_episode_is_action(rules):
    assert _evaluate(rules, _counts(geofence_open_now=5, geofence_high_open_now=1))["state"] == "action"


def test_p0_episode_still_makes_the_tile_action(rules):
    assert _evaluate(rules, _counts(opened_24h=1, open_now=1, notified_24h=1))["state"] == "action"


def test_geofence_episodes_do_not_count_as_critical_events_opened(rules):
    out = _evaluate(rules, _counts(geofence_open_now=2))
    assert out["headline"]["value"] == 0
    assert out["headline"]["text"] == "0 critical events opened in the last 24 hours"


def test_geofence_supporting_line(rules):
    out = _evaluate(rules, _counts(geofence_open_now=5, geofence_high_open_now=2))
    lines = [s for s in out["supporting"] if str(s["label"]).startswith("Geofence")]
    assert len(lines) == 1, out["supporting"]
    line = lines[0]
    assert line["value"] == 5
    assert "2" in f"{line['label']} {line['unit']}" and "high" in f"{line['label']} {line['unit']}"


def test_end_to_end_parked_in_fence_is_not_action_until_a_high_one_opens(res, rules):
    t = res.Table(CE)
    for item in _world():
        if item["episodeKey"].startswith("EP#") and not (item.get("family") == "geofence"
                                                         and item.get("severity") == "info"):
            t.delete_item(Key={"vehicleId": item["vehicleId"], "episodeKey": item["episodeKey"]})
    figures = safety.read(ENV, Clients(ddb=res, s3=None), NOW)["all"]
    assert thresholds.evaluate("safety", figures, rules["safety"], NOW)["state"] != "action"
    t.put_item(Item=_ep("car-a1", "critical_event.vehicle_moved", 10 * 60 * 1000, family="geofence",
                        severity="high"))
    figures = safety.read(ENV, Clients(ddb=res, s3=None), NOW)["all"]
    assert thresholds.evaluate("safety", figures, rules["safety"], NOW)["state"] == "action"
