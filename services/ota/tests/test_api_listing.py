# SPDX-License-Identifier: Apache-2.0
"""List and detail reads for the CS portal Software screens, campaign links and the CORS origin (T7.2-T7.5)."""
from __future__ import annotations

import json

import pytest

import services.ota.api as api
from services.ota import listing
from services.ota.tests.fakes import (OPERATOR_A, OPERATOR_B, RELEASE_A, RUNNER, api_event, bundle_row,
                                      campaign_body, campaign_row, recall_body, use_recall_model, user)

CATALOG = ("GET", f"{api.P}/catalog/packages")
BUNDLES = ("GET", f"{api.P}/bundles")
CAMPAIGNS = ("GET", f"{api.P}/campaigns")
CAMPAIGN = ("GET", f"{api.P}/campaigns/{{campaignId}}")


@pytest.fixture(autouse=True)
def _wire(monkeypatch, deps):
    monkeypatch.setattr(api, "_deps", deps)
    monkeypatch.delenv("OTA_CORS_ALLOWED_ORIGIN", raising=False)


def _get(route, actor, path_params=None, query=None):
    event = api_event(*route, actor, path_params=path_params)
    event["body"] = None
    event["queryStringParameters"] = query
    resp = api.handler(event, None)
    return resp["statusCode"], json.loads(resp["body"]), resp["headers"]


def _seed_campaigns(deps, n=5):
    for i in range(n):
        deps.campaigns.seed(campaign_row("RUNNING", campaignId=f"camp-{i}", createdAtMs=1000 + i,
                                         softwareCampaignId="swc-7" if i % 2 else "swc-8",
                                         authorizations={"1": {"signature": b"x" * 64}},
                                         signLog=[{"x": 1}], **{"WAVE_READY#1": {"terminal": 2}},
                                         startRequest={"sub": "sub-op-a", "federatedIds": ["alias"],
                                                       "contentHash": "h", "requestedAtMs": 5}))


# ── lists ────────────────────────────────────────────────────────────────────


def test_catalog_list_projects_only_the_listed_attributes(deps):
    deps.catalog.page_size = 1   # several pages
    status, body, _ = _get(CATALOG, RELEASE_A)
    assert status == 200 and body["truncated"] is False
    assert {(i["packageId"], i["version"]) for i in body["items"]} == {
        (k[0], k[1]) for k in deps.catalog.items}
    for item in body["items"]:
        assert set(item) <= set(listing.CATALOG_LIST_ATTRIBUTES), set(item) - set(listing.CATALOG_LIST_ATTRIBUTES)
    for call in deps.catalog.scans:
        assert sorted(call["ExpressionAttributeNames"].values()) == sorted(listing.CATALOG_LIST_ATTRIBUTES)
        assert call["Select"] == "SPECIFIC_ATTRIBUTES"


def test_bundle_list_has_sil_results_and_never_signed_releases(deps):
    deps.bundles.seed(bundle_row("QA", version="5.1.0-rc", silResults=[{"suite": "happy-path", "passed": True}],
                                 signedReleases={"QA": {"manifestBytes": b"m" * 100}}, signLog=[{"x": 1}],
                                 promotionRequest={"sub": "sub-rel-a", "federatedIds": ["alias"],
                                                   "contentHash": "h", "requestedAtMs": 1}))
    status, body, _ = _get(BUNDLES, OPERATOR_A)
    assert status == 200
    qa = next(i for i in body["items"] if i["version"] == "5.1.0-rc")
    assert qa["silResults"] == [{"suite": "happy-path", "passed": True}]
    assert qa["promotionRequest"] == {"sub": "sub-rel-a", "contentHash": "h", "requestedAtMs": 1}
    for item in body["items"]:
        assert "signedReleases" not in item and "signLog" not in item


def test_campaign_list_is_newest_first_and_filters_by_software_campaign(deps):
    _seed_campaigns(deps)
    status, body, _ = _get(CAMPAIGNS, OPERATOR_A)
    assert status == 200
    assert [c["campaignId"] for c in body["items"]] == ["camp-4", "camp-3", "camp-2", "camp-1", "camp-0"]
    for c in body["items"]:
        assert set(c) <= set(listing.CAMPAIGN_LIST_ATTRIBUTES)
    status, body, _ = _get(CAMPAIGNS, OPERATOR_A, query={"softwareCampaignId": "swc-7"})
    assert status == 200 and [c["campaignId"] for c in body["items"]] == ["camp-3", "camp-1"]


def test_campaign_list_filter_rejects_a_non_ascii_id(deps):
    status, body, _ = _get(CAMPAIGNS, OPERATOR_A, query={"softwareCampaignId": "swc\u00e9"})
    assert status == 400 and body["error"] == "INVALID_ID"


def test_list_stops_at_the_cap_and_says_truncated(deps, monkeypatch):
    _seed_campaigns(deps, n=5)
    deps.campaigns.page_size = 2
    monkeypatch.setattr(listing, "MAX_LIST_ITEMS", 3)
    rows, truncated = listing.scan_projected(deps.campaigns, listing.CAMPAIGN_LIST_ATTRIBUTES, 3)
    assert len(rows) == 3 and truncated is True
    rows, truncated = listing.scan_projected(deps.campaigns, listing.CAMPAIGN_LIST_ATTRIBUTES, 5)
    assert len(rows) == 5 and truncated is False


def test_software_campaign_filter_runs_before_the_cap(deps, monkeypatch):
    for i in range(6):
        deps.campaigns.seed(campaign_row("RUNNING", campaignId=f"camp-{i}", createdAtMs=i,
                                         softwareCampaignId="swc-late" if i >= 4 else "swc-early"))
    deps.campaigns.page_size = 2
    monkeypatch.setattr(listing, "MAX_LIST_ITEMS", 2)
    out = listing.list_campaigns(deps, "swc-late")
    assert [c["campaignId"] for c in out["items"]] == ["camp-5", "camp-4"] and out["truncated"] is False


def test_campaign_detail_drops_authorizations_sign_log_and_identities(deps):
    _seed_campaigns(deps, n=1)
    status, body, _ = _get(CAMPAIGN, OPERATOR_B, path_params={"campaignId": "camp-0"})
    assert status == 200
    assert body["campaignId"] == "camp-0" and body["waves"] and body["cohort"]
    assert set(body) <= set(listing.CAMPAIGN_DETAIL_ATTRIBUTES), set(body) - set(listing.CAMPAIGN_DETAIL_ATTRIBUTES)
    assert "authorizations" not in body and "signLog" not in body and "WAVE_READY#1" not in body
    assert body["startRequest"] == {"sub": "sub-op-a", "contentHash": "h", "requestedAtMs": 5}


def test_campaign_detail_404(deps):
    status, body, _ = _get(CAMPAIGN, OPERATOR_A, path_params={"campaignId": "nope"})
    assert status == 404 and body["error"] == "NOT_FOUND"


@pytest.mark.parametrize("route", [CATALOG, BUNDLES, CAMPAIGNS, CAMPAIGN])
def test_list_routes_need_an_ota_group_and_refuse_the_runner(deps, route):
    params = {"campaignId": "camp-0"} if route is CAMPAIGN else None
    status, body, _ = _get(route, user("sub-plain", "connected-services", fed="alias-p"), path_params=params)
    assert status == 403, body
    status, _, _ = _get(route, RUNNER, path_params=params)
    assert status == 403
    assert getattr(deps.catalog, "scans", []) == [] and getattr(deps.campaigns, "scans", []) == []


# ── links ────────────────────────────────────────────────────────────────────


def _create(deps, **over):
    resp = api.handler(api_event("POST", f"{api.P}/campaigns", OPERATOR_A, body=campaign_body(**over)), None)
    return resp["statusCode"], json.loads(resp["body"])


def test_create_stores_software_campaign_and_recall_links(deps):
    use_recall_model(deps)   # the recall link is checked against the FI recall index at create (D-223b)
    resp = api.handler(api_event("POST", f"{api.P}/campaigns", OPERATOR_A,
                                 body=recall_body(softwareCampaignId="swc-7")), None)
    status, body = resp["statusCode"], json.loads(resp["body"])
    assert status == 201, body
    row = deps.campaigns.item(campaignId="camp-1")
    assert row["softwareCampaignId"] == "swc-7" and row["recallCampaignId"] == "25V-001"


def test_create_without_links_stores_none(deps):
    status, _ = _create(deps)
    assert status == 201
    row = deps.campaigns.item(campaignId="camp-1")
    assert "softwareCampaignId" not in row and "recallCampaignId" not in row


@pytest.mark.parametrize("field", ["softwareCampaignId", "recallCampaignId"])
def test_create_refuses_a_bad_link_and_writes_nothing(deps, field):
    status, body = _create(deps, **{field: "x" * 65})
    assert status == 400 and body["error"] == "INVALID_ID"
    assert deps.campaigns.writes == []


@pytest.mark.parametrize("field", ["softwareCampaignId", "recallCampaignId"])
def test_links_are_not_editable(deps, field):
    deps.campaigns.seed(campaign_row("CREATED"))
    resp = api.handler(api_event("PATCH", f"{api.P}/campaigns/{{campaignId}}", OPERATOR_A,
                                 path_params={"campaignId": "camp-1"}, body={field: "swc-9"}), None)
    assert resp["statusCode"] == 400
    assert deps.campaigns.writes == []


# ── CORS ─────────────────────────────────────────────────────────────────────


def test_responses_carry_the_configured_origin_only(deps, monkeypatch):
    monkeypatch.setenv("OTA_CORS_ALLOWED_ORIGIN", "https://portal.example.invalid")
    event = api_event(*CATALOG, RELEASE_A)
    event["headers"] = {"Origin": "https://evil.example.invalid"}
    for resp in (api.handler(event, None),
                 api.handler(api_event("GET", f"{api.P}/nope", RELEASE_A), None),
                 api.handler({"httpMethod": "GET", "resource": CATALOG[1], "requestContext": {}}, None)):
        assert resp["headers"]["Access-Control-Allow-Origin"] == "https://portal.example.invalid"
        assert resp["headers"]["Vary"] == "Origin"


def test_no_cors_header_without_the_setting(deps):
    resp = api.handler(api_event(*CATALOG, RELEASE_A), None)
    assert "Access-Control-Allow-Origin" not in resp["headers"]
