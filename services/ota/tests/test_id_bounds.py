# SPDX-License-Identifier: Apache-2.0
"""D31 cloud obligation (security cycle 2 W3): every campaignId CMS accepts or mints is ASCII and at most
64 bytes, so the car never refuses a HOLD for a campaign whose OFFER it accepted."""
from __future__ import annotations

import json

import pytest

import services.ota.api as api
from services.ota import transitions as t
from services.ota.approvals import OtaRefused
from services.ota.tests.fakes import OPERATOR_A, RUNNER, api_event, campaign_body, qa_released_bundle_row

MAX_ID_BYTES = 64
P = api.P
BENCH_VIN = "MER00000000000101"


def _is_bounded_ascii(s: str) -> bool:
    return isinstance(s, str) and s.isascii() and 0 < len(s.encode("utf-8")) <= MAX_ID_BYTES


def test_create_campaign_accepts_a_64_byte_ascii_id(deps):
    cid = "c" * MAX_ID_BYTES
    t.create_campaign(deps, OPERATOR_A, campaign_body(campaignId=cid))
    assert deps.campaigns.item(campaignId=cid)["status"] == t.CAMPAIGN_CREATED


@pytest.mark.parametrize("cid", ["c" * (MAX_ID_BYTES + 1), "c" * 200, "camp-\u00e9", "c" * 63 + "\u00e9"],
                         ids=["65-bytes", "200-bytes", "non-ascii", "64-chars-65-bytes"])
def test_create_campaign_refuses_overlong_or_non_ascii_id(deps, cid):
    with pytest.raises(OtaRefused):
        t.create_campaign(deps, OPERATOR_A, campaign_body(campaignId=cid))
    assert deps.campaigns.items == {}


def test_create_campaign_route_refuses_overlong_id_with_400(deps, monkeypatch):
    monkeypatch.setattr(api, "_deps", deps)
    resp = api.handler(api_event("POST", f"{P}/campaigns", OPERATOR_A,
                                 body=campaign_body(campaignId="c" * (MAX_ID_BYTES + 1))), None)
    assert resp["statusCode"] == 400
    assert deps.campaigns.items == {}


def test_sil_bench_campaign_minted_id_is_bounded_ascii(deps, monkeypatch):
    monkeypatch.setattr(api, "_deps", deps)
    deps.bundles.seed(qa_released_bundle_row())
    body = {"bundleId": "meridian-m1", "bundleVersion": "5.0.0-rc", "channel": "QA", "vins": [BENCH_VIN],
            "ttlSeconds": 3600}
    resp = api.handler(api_event("POST", f"{P}/sil/campaigns", RUNNER, body=body), None)
    assert resp["statusCode"] == 201
    cid = json.loads(resp["body"])["campaignId"]
    assert _is_bounded_ascii(cid), cid
    assert deps.campaigns.item(campaignId=cid) is not None
