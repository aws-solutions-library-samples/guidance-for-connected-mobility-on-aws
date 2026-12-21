# SPDX-License-Identifier: Apache-2.0
"""Every mutating route checks the Cognito group and logs the actor's ``sub`` (spec § OTA API)."""
from __future__ import annotations

import json
import logging

import pytest

import services.ota.api as api
from services.ota.approvals import OTA_CAMPAIGN_OPERATOR, SW_RELEASE_MANAGER
from services.ota.tests.fakes import signed_messages
from services.ota.tests.fakes import (
    OUTSIDER,
    RUNNER,
    USER_ACCESS_WITH_RUNNER_SCOPE,
    api_event,
    bundle_row,
    campaign_row,
    user,
)

PARAMS = {"campaignId": "camp-1", "bundleId": "meridian-m1", "version": "5.0.0-rc", "packageId": "BMS", "wave": "1"}
USER_ROUTES = [(m, r, g) for m, r, g in api.MUTATING_ROUTES if g != api.RUNNER]
_ids = [f"{m} {r.removeprefix(api.P)}" for m, r, _ in api.MUTATING_ROUTES]
_user_ids = [f"{m} {r.removeprefix(api.P)}" for m, r, _ in USER_ROUTES]


@pytest.fixture(autouse=True)
def _wire(deps, monkeypatch):
    monkeypatch.setattr(api, "_deps", deps)
    deps.bundles.seed(bundle_row("QA"))
    deps.campaigns.seed(campaign_row("CREATED"))


def _member_of(groups) -> object:
    return RUNNER if groups == api.RUNNER else user("sub-audit-7f3a", sorted(groups)[0])


def test_route_table_covers_spec_route_families():
    paths = {r for _, r, _ in api.MUTATING_ROUTES}
    for fragment in ("/catalog/", "/bundles", "/promotion-approval", "/sil/results", "/sil/campaigns",
                     "/start-request", "/start-approval", "/halt", "/resume", "/cancel", "/extension-approval"):
        assert any(fragment in p for p in paths), fragment


@pytest.mark.parametrize("method,resource,groups", USER_ROUTES, ids=_user_ids)
def test_mutating_route_refuses_user_outside_route_groups(deps, method, resource, groups):
    resp = api.handler(api_event(method, resource, OUTSIDER, path_params=PARAMS, body={}), None)
    assert resp["statusCode"] == 403
    assert signed_messages(deps) == [] and deps.control.records == []


@pytest.mark.parametrize("method,resource,groups", USER_ROUTES, ids=_user_ids)
def test_mutating_route_refuses_the_other_persona_where_not_eligible(deps, method, resource, groups):
    others = {SW_RELEASE_MANAGER, OTA_CAMPAIGN_OPERATOR} - set(groups)
    if not others:
        pytest.skip("route accepts both personas (approval route, D19)")
    resp = api.handler(api_event(method, resource, user("sub-x", others.pop()), path_params=PARAMS, body={}), None)
    assert resp["statusCode"] == 403


@pytest.mark.parametrize("method,resource,groups", api.MUTATING_ROUTES, ids=_ids)
def test_mutating_route_logs_actor_sub(deps, caplog, method, resource, groups):
    actor = _member_of(groups)
    with caplog.at_level(logging.INFO, logger=api.__name__):
        api.handler(api_event(method, resource, actor, path_params=PARAMS, body={}), None)
    lines = [json.loads(r.getMessage()) for r in caplog.records if r.getMessage().startswith("{")]
    audit = [ln for ln in lines if ln.get("event") == "ota_mutation"]
    assert audit, "no ota_mutation audit line"
    assert audit[0]["actor_sub"] == actor.sub
    assert audit[0]["route"] == f"{method} {resource}"


@pytest.mark.parametrize("method,resource,groups", api.MUTATING_ROUTES, ids=_ids)
def test_refused_mutation_is_logged_with_actor_sub(deps, caplog, method, resource, groups):
    with caplog.at_level(logging.INFO, logger=api.__name__):
        api.handler(api_event(method, resource, OUTSIDER, path_params=PARAMS, body={}), None)
    lines = [json.loads(r.getMessage()) for r in caplog.records if r.getMessage().startswith("{")]
    assert any(ln.get("actor_sub") == OUTSIDER.sub and ln.get("outcome") == "forbidden" for ln in lines)


def test_actor_from_event_parses_claims():
    ev = api_event("POST", f"{api.P}/campaigns", user("s1", OTA_CAMPAIGN_OPERATOR, fed="fed-1"))
    a = api.actor_from_event(ev)
    assert a.sub == "s1" and a.groups == {OTA_CAMPAIGN_OPERATOR} and a.federated_ids == {"fed-1"}
    r = api.actor_from_event(api_event("POST", f"{api.P}/sil/results", RUNNER))
    assert r.has_runner_scope and r.groups == frozenset()
    assert r.token_use == "access" and r.username is None and r.client_id == RUNNER.client_id
    u = api.actor_from_event(api_event("POST", f"{api.P}/sil/results", USER_ACCESS_WITH_RUNNER_SCOPE))
    assert u.has_runner_scope and u.username == USER_ACCESS_WITH_RUNNER_SCOPE.username
    assert u.groups == USER_ACCESS_WITH_RUNNER_SCOPE.groups and u.token_use == "access"


def test_missing_claims_refused(deps):
    ev = api_event("POST", f"{api.P}/campaigns", OUTSIDER)
    ev["requestContext"] = {}
    assert api.handler(ev, None)["statusCode"] in (401, 403)
