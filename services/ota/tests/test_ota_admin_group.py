# SPDX-License-Identifier: Apache-2.0
"""Security g7a c1 W1: the OTA platform-admin role (D34) belongs to a configurable Cognito group.

Env ``OTA_ADMIN_GROUP`` (CDK context ``otaAdminGroup``) names it; absent means ``platform-admin``. On a deployment
that points it elsewhere (staging: hand-managed ``ota-admin``), the auto-assigned ``platform-admin`` group gets no OTA
action at all, and a broken value gives the role to no one.
"""
from __future__ import annotations

import json

import pytest

import services.ota.api as api
from services.ota import transitions as t
from services.ota.approvals import PLATFORM_ADMIN
from services.ota.tests.fakes import OPERATOR_A, api_event, bundle_row, campaign_row, user

PARAMS = {"campaignId": "camp-1", "bundleId": "meridian-m1", "version": "5.0.0-rc", "packageId": "BMS", "wave": "1"}
USER_ROUTES = [(m, r) for m, r, g in api.MUTATING_ROUTES if g != api.RUNNER]
READ_ROUTES = [r[:2] for r in api.READ_ROUTES]
EMPLOYEE = user("sub-employee", PLATFORM_ADMIN)          # every Federate sign-in on staging
OTA_ADMIN = user("sub-ota-admin", "ota-admin", PLATFORM_ADMIN)


@pytest.fixture
def ota_admin_env(monkeypatch, deps):
    monkeypatch.setenv("OTA_ADMIN_GROUP", "ota-admin")
    monkeypatch.setattr(api, "_deps", deps)
    deps.bundles.seed(bundle_row("QA"))
    deps.campaigns.seed(campaign_row("CREATED"))
    return deps


# ── The setting ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize("env,expected", [({}, "platform-admin"), ({"OTA_ADMIN_GROUP": ""}, "platform-admin"),
                                          ({"OTA_ADMIN_GROUP": "ota-admin"}, "ota-admin"),
                                          ({"OTA_ADMIN_GROUP": "platform-admin"}, "platform-admin")])
def test_admin_group_setting(env, expected):
    assert api.admin_group_setting(env) == expected


@pytest.mark.parametrize("value", ["ota-admin,platform-admin", "ota admin", " ota-admin", "sw-release-manager",
                                   "ota-campaign-operator", "x" * 129, "fleet-operator", "fleet-viewer", "fleet-guest",
                                   "connect-agent", "product-engineer"])
def test_broken_admin_group_setting_gives_the_role_to_no_one(value):
    assert api.admin_group_setting({"OTA_ADMIN_GROUP": value}) is None


def test_roles_map_the_configured_group_only():
    assert api.ota_roles(frozenset({"platform-admin"}), "ota-admin") == frozenset()
    assert PLATFORM_ADMIN in api.ota_roles(frozenset({"ota-admin"}), "ota-admin")
    assert api.ota_roles(frozenset({"platform-admin"}), "platform-admin") == frozenset({PLATFORM_ADMIN})
    assert api.ota_roles(frozenset({"platform-admin", "ota-admin"}), None) == frozenset({"ota-admin"})
    assert api.ota_roles(frozenset({"sw-release-manager"}), "ota-admin") == frozenset({"sw-release-manager"})


# ── Routes with OTA_ADMIN_GROUP=ota-admin ───────────────────────────────────


@pytest.mark.parametrize("method,resource", USER_ROUTES, ids=[f"{m} {r}" for m, r in USER_ROUTES])
def test_auto_assigned_platform_admin_refused_on_every_user_route(ota_admin_env, method, resource):
    resp = api.handler(api_event(method, resource, EMPLOYEE, path_params=PARAMS, body={}), None)
    assert resp["statusCode"] == 403, resp
    assert json.loads(resp["body"])["error"] == "FORBIDDEN"


@pytest.mark.parametrize("method,resource", READ_ROUTES)
def test_auto_assigned_platform_admin_refused_on_every_read_route(ota_admin_env, method, resource):
    resp = api.handler(api_event(method, resource, EMPLOYEE, path_params=PARAMS), None)
    assert resp["statusCode"] == 403, resp
    assert json.loads(resp["body"])["error"] == "FORBIDDEN"


@pytest.mark.parametrize("method,resource", USER_ROUTES, ids=[f"{m} {r}" for m, r in USER_ROUTES])
def test_configured_admin_group_passes_every_user_route(ota_admin_env, method, resource):
    resp = api.handler(api_event(method, resource, OTA_ADMIN, path_params=PARAMS, body={}), None)
    assert resp["statusCode"] != 403, resp


def test_configured_admin_self_approves_and_record_names_the_group(ota_admin_env):
    deps = ota_admin_env
    deps.admin_self_approval = True
    deps.assignments.append("camp-1", 1, ["MER00000000000101", "MER00000000000102"])
    admin = api.actor_from_event(api_event("POST", "/x", OTA_ADMIN))
    t.request_start(deps, admin, "camp-1")
    resp = api.handler(api_event("POST", f"{api.P}/campaigns/{{campaignId}}/start-approval", OTA_ADMIN,
                                 path_params=PARAMS), None)
    assert resp["statusCode"] == 200, resp
    approval = deps.campaigns.item(campaignId="camp-1")["startApproval"]
    assert approval["selfApproved"] is True
    assert approval["approverGroups"] == ["ota-admin"]


def test_employee_cannot_approve_an_operators_request(ota_admin_env):
    """The auto-assigned group isn't an approver either, so 'any two employees' doesn't hold."""
    t.request_start(ota_admin_env, OPERATOR_A, "camp-1")
    resp = api.handler(api_event("POST", f"{api.P}/campaigns/{{campaignId}}/start-approval", EMPLOYEE,
                                 path_params=PARAMS), None)
    assert resp["statusCode"] == 403, resp


def test_broken_setting_refuses_both_groups(monkeypatch, deps):
    monkeypatch.setenv("OTA_ADMIN_GROUP", "ota-admin,platform-admin")
    monkeypatch.setattr(api, "_deps", deps)
    for actor in (EMPLOYEE, OTA_ADMIN):
        resp = api.handler(api_event("GET", READ_ROUTES[0][1], actor, path_params=PARAMS), None)
        assert resp["statusCode"] == 403, resp


def test_default_keeps_platform_admin(monkeypatch, deps):
    monkeypatch.delenv("OTA_ADMIN_GROUP", raising=False)
    monkeypatch.setattr(api, "_deps", deps)
    resp = api.handler(api_event("GET", READ_ROUTES[0][1], EMPLOYEE, path_params=PARAMS), None)
    assert resp["statusCode"] != 403, resp


def test_runner_check_sees_unmapped_token_groups(monkeypatch):
    """Review g7a c3 S1: a runner-shaped token that holds only `platform-admin` (no OTA role when the admin group is
    `ota-admin`) still has groups, so it isn't the runner even with every other runner property."""
    from services.ota import approvals as ap  # noqa: PLC0415
    monkeypatch.setenv("OTA_ADMIN_GROUP", "ota-admin")
    event = {"requestContext": {"authorizer": {"claims": {
        "sub": "runnerclient0001", "cognito:groups": "platform-admin", "scope": ap.SIL_RUNNER_SCOPE,
        "client_id": "runnerclient0001", "token_use": "access"}}}}
    actor = api.actor_from_event(event)
    assert actor.groups == frozenset() and actor.token_groups == frozenset({"platform-admin"})
    assert ap.is_runner(actor, "runnerclient0001") is False
    event["requestContext"]["authorizer"]["claims"].pop("cognito:groups")
    assert ap.is_runner(api.actor_from_event(event), "runnerclient0001") is True
