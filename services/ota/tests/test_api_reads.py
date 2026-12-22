# SPDX-License-Identifier: Apache-2.0
"""Read routes follow every page; malformed input is a 400 that writes nothing (T5.3, architect-added)."""
from __future__ import annotations

import json

import pytest

import services.ota.api as api
from services.ota.tests.fakes import signed_messages
from services.ota.tests.fakes import OPERATOR_A, RELEASE_A, api_event, bundle_row, campaign_row

ROLLOUT = ("GET", f"{api.P}/campaigns/{{campaignId}}/rollout")
WAVE_ROLLOUT = ("GET", f"{api.P}/campaigns/{{campaignId}}/waves/{{wave}}/rollout")
VINS = [f"MRDN00000000000{i:02d}" for i in range(1, 8)]   # 7 rows over the fake's 2-row pages


@pytest.fixture(autouse=True)
def _wire(monkeypatch, deps):
    monkeypatch.setattr(api, "_deps", deps)


def _seed_status(deps):
    deps.campaigns.seed(campaign_row("RUNNING"))
    for i, vin in enumerate(VINS):
        deps.vehicle_status.seed({"vin": vin, "campaignId": "camp-1", "wave": 1 + (i % 2),
                                  "state": "INSTALLED" if i < 4 else "DOWNLOADING"})
    deps.vehicle_status.seed({"vin": VINS[0], "campaignId": "camp-other", "wave": 1, "state": "FAILED"})


def test_rollout_reads_every_page(deps):
    _seed_status(deps)
    resp = api.handler(api_event(*ROLLOUT, OPERATOR_A, path_params={"campaignId": "camp-1"}), None)
    assert resp["statusCode"] == 200
    body = json.loads(resp["body"])
    assert sorted(v["vin"] for v in body["vehicles"]) == VINS
    assert body["counts"] == {"INSTALLED": 4, "DOWNLOADING": 3}


def test_wave_rollout_filters_after_reading_every_page(deps):
    _seed_status(deps)
    resp = api.handler(api_event(*WAVE_ROLLOUT, OPERATOR_A, path_params={"campaignId": "camp-1", "wave": "2"}), None)
    assert resp["statusCode"] == 200
    assert sorted(v["vin"] for v in json.loads(resp["body"])["vehicles"]) == VINS[1::2]


def test_malformed_json_body_is_400_and_writes_nothing(deps):
    deps.bundles.seed(bundle_row("DRAFT"))
    event = api_event("POST", f"{api.P}/bundles/{{bundleId}}/versions/{{version}}/publish", RELEASE_A,
                      path_params={"bundleId": "meridian-m1", "version": "5.0.0-rc"})
    event["body"] = "{not json"
    resp = api.handler(event, None)
    assert resp["statusCode"] == 400
    assert deps.bundles.writes == [] and signed_messages(deps) == []


def test_missing_path_parameter_is_400(deps):
    deps.campaigns.seed(campaign_row("RUNNING"))
    resp = api.handler(api_event("POST", f"{api.P}/campaigns/{{campaignId}}/halt", OPERATOR_A, path_params={},
                                 body={"wave": 1, "reason": "x"}), None)
    assert resp["statusCode"] == 400
    assert deps.campaigns.writes == [] and deps.control.records == []
