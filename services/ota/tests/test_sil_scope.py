# SPDX-License-Identifier: Apache-2.0
"""S6 (SiL routes refuse user tokens) and S17 (runner scope: single-VIN bench campaigns on QA only).

D31 runner identity: the runner is an access token with ``token_use = access``, no ``username``, no
``cognito:groups`` and ``client_id`` equal to the configured runner client (``OtaDeps.runner_client_id``).
Holding the ``ota-api/sil.runner`` scope alone is not enough.
"""
from __future__ import annotations

import json

import pytest

import services.ota.api as api
from services.ota import approvals as ap
from services.ota.tests.fakes import signed_messages
from services.ota.tests.fakes import (
    MANIFEST_RC,
    NOT_RUNNER_WITH_SCOPE,
    OTHER_CLIENT_CREDENTIALS,
    USER_ACCESS_WITH_RUNNER_SCOPE,
    OPERATOR_A,
    RELEASE_A,
    RUNNER,
    api_event,
    bundle_row,
    campaign_row,
    qa_released_bundle_row,
)

P = api.P
BENCH_VIN = "MER00000000000101"


@pytest.fixture(autouse=True)
def _wire(deps, monkeypatch):
    monkeypatch.setattr(api, "_deps", deps)
    deps.bundles.seed(qa_released_bundle_row())
    yield


def _sil_result_body() -> dict:
    return {"bundleId": "meridian-m1", "version": "5.0.0-rc", "manifestSha256": MANIFEST_RC,
            "suite": "happy-path", "suiteCommit": "c0ffee1", "passed": True, "evidenceKey": "sil/runs/r1/report.json"}


def _bench_campaign_body(**over) -> dict:
    body = {"bundleId": "meridian-m1", "bundleVersion": "5.0.0-rc", "channel": "QA", "vins": [BENCH_VIN],
            "ttlSeconds": 3600}
    body.update(over)
    return body


# ── S6 ───────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("actor", [RELEASE_A, OPERATOR_A], ids=["release-manager", "operator"])
def test_s6_sil_results_refuse_user_token(deps, actor):
    resp = api.handler(api_event("POST", f"{P}/sil/results", actor, body=_sil_result_body()), None)
    assert resp["statusCode"] == 403
    assert deps.bundles.item(bundleId="meridian-m1", version="5.0.0-rc")["silResults"] == bundle_row("QA")["silResults"]


def test_s6_sil_results_accept_runner_scope(deps):
    before = len(deps.bundles.item(bundleId="meridian-m1", version="5.0.0-rc")["silResults"])
    resp = api.handler(api_event("POST", f"{P}/sil/results", RUNNER, body=_sil_result_body()), None)
    assert resp["statusCode"] in (200, 201)
    assert len(deps.bundles.item(bundleId="meridian-m1", version="5.0.0-rc")["silResults"]) == before + 1


@pytest.mark.parametrize("actor", [RELEASE_A, OPERATOR_A], ids=["release-manager", "operator"])
def test_s6_sil_campaign_route_refuses_user_token(deps, actor):
    resp = api.handler(api_event("POST", f"{P}/sil/campaigns", actor, body=_bench_campaign_body()), None)
    assert resp["statusCode"] == 403


_NOT_RUNNER_IDS = ["user-access-token-with-scope", "user-access-token-no-groups", "other-client-credentials",
                   "id-token-shape", "runner-client-with-groups"]


@pytest.mark.parametrize("actor", NOT_RUNNER_WITH_SCOPE, ids=_NOT_RUNNER_IDS)
def test_s6_scope_alone_is_not_the_runner(deps, actor):
    assert actor.has_runner_scope
    assert ap.is_runner(actor, deps.runner_client_id) is False
    with pytest.raises(ap.Forbidden):
        ap.require_runner_scope(actor, deps.runner_client_id)


def test_s6_runner_is_the_configured_client_credentials_token(deps):
    assert ap.is_runner(RUNNER, deps.runner_client_id) is True
    ap.require_runner_scope(RUNNER, deps.runner_client_id)


def test_s6_runner_client_id_comes_from_config_not_the_token(deps):
    """The same runner token is refused once config names another client; an unset id matches nothing."""
    assert ap.is_runner(RUNNER, OTHER_CLIENT_CREDENTIALS.client_id) is False
    assert ap.is_runner(RUNNER, "") is False
    assert ap.is_runner(OTHER_CLIENT_CREDENTIALS, OTHER_CLIENT_CREDENTIALS.client_id) is True


@pytest.mark.parametrize("actor", NOT_RUNNER_WITH_SCOPE, ids=_NOT_RUNNER_IDS)
def test_s6_sil_results_refuse_scope_holders_that_are_not_the_runner(deps, actor):
    resp = api.handler(api_event("POST", f"{P}/sil/results", actor, body=_sil_result_body()), None)
    assert resp["statusCode"] == 403
    assert deps.bundles.item(bundleId="meridian-m1", version="5.0.0-rc")["silResults"] == bundle_row("QA")["silResults"]


@pytest.mark.parametrize("actor", NOT_RUNNER_WITH_SCOPE, ids=_NOT_RUNNER_IDS)
def test_s6_sil_campaigns_refuse_scope_holders_that_are_not_the_runner(deps, actor):
    resp = api.handler(api_event("POST", f"{P}/sil/campaigns", actor, body=_bench_campaign_body()), None)
    assert resp["statusCode"] == 403
    assert deps.campaigns.items == {}
    assert signed_messages(deps) == []


def test_s6_runner_refused_when_config_names_another_client(deps):
    deps.runner_client_id = OTHER_CLIENT_CREDENTIALS.client_id
    resp = api.handler(api_event("POST", f"{P}/sil/results", RUNNER, body=_sil_result_body()), None)
    assert resp["statusCode"] == 403


def test_s17_user_access_token_with_scope_is_refused_on_normal_routes_too(deps):
    """A portal user whose token wrongly lists the runner scope gets no runner privileges and is not
    silently treated as the runner on a human route either (require_user_token refuses the scope)."""
    with pytest.raises(ap.Forbidden):
        ap.require_user_token(USER_ACCESS_WITH_RUNNER_SCOPE)


# ── S17 ──────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("method,resource", [(m, r) for m, r, g in api.MUTATING_ROUTES if g != api.RUNNER],
                         ids=lambda x: str(x))
def test_s17_runner_scope_refused_on_every_normal_mutating_route(deps, method, resource):
    deps.campaigns.seed(campaign_row("START_REQUESTED"))
    params = {"campaignId": "camp-1", "bundleId": "meridian-m1", "version": "5.0.0-rc", "packageId": "BMS", "wave": "1"}
    resp = api.handler(api_event(method, resource, RUNNER, path_params=params, body={}), None)
    assert resp["statusCode"] == 403
    assert deps.campaigns.item(campaignId="camp-1")["status"] == "START_REQUESTED"
    assert signed_messages(deps) == []


def test_s17_runner_bench_campaign_single_vin_qa_starts_without_human(deps):
    resp = api.handler(api_event("POST", f"{P}/sil/campaigns", RUNNER, body=_bench_campaign_body()), None)
    assert resp["statusCode"] == 201
    cid = json.loads(resp["body"])["campaignId"]
    row = deps.campaigns.item(campaignId=cid)
    assert row["status"] == "RUNNING" and row["channel"] == "QA" and row["cohort"]["vins"] == [BENCH_VIN]
    assert row["expiresAtMs"] > deps.now_ms()


@pytest.mark.parametrize("over,why", [
    ({"channel": "PROD"}, "PROD channel"),
    ({"channel": "DEV"}, "DEV channel"),
    ({"vins": [BENCH_VIN, "MER00000000000102"]}, "two VINs"),
    ({"vins": []}, "no VIN"),
    ({"vins": ["MER00000000000999"]}, "VIN not in meridian-bench thing group"),
    ({"ttlSeconds": None}, "no TTL"),
], ids=lambda x: x if isinstance(x, str) else "")
def test_s17_runner_bench_campaign_limits(deps, over, why):
    resp = api.handler(api_event("POST", f"{P}/sil/campaigns", RUNNER, body=_bench_campaign_body(**over)), None)
    assert resp["statusCode"] in (400, 403), why
    assert deps.campaigns.items == {}
    assert signed_messages(deps) == []
