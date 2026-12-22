# SPDX-License-Identifier: Apache-2.0
"""D34: a federated platform admin can run the whole OTA flow alone, including approving their own request.

Self-approval needs the deployment setting (``OtaDeps.admin_self_approval``, env ``OTA_ADMIN_SELF_APPROVAL=true``).
Everyone else keeps the two-person rule, a native admin is refused, and the SiL routes stay runner-only.
"""
from __future__ import annotations

import json
import logging

import pytest

import services.ota.api as api
from services.ota import approvals as ap
from services.ota import signing as s
from services.ota import transitions as t
from services.ota.approvals import PLATFORM_ADMIN, Actor
from services.ota.tests.fakes import signed_messages
from services.ota.tests.fakes import (
    OPERATOR_A,
    RELEASE_A,
    api_event,
    bundle_row,
    campaign_row,
    user,
)
from services.ota.tests.test_signing import DAY_MS, FIRST_NOT_BEFORE, _running

BID, VER = "meridian-m1", "5.0.0-rc"
ADMIN = user("sub-admin-1", PLATFORM_ADMIN)
ADMIN_B = user("sub-admin-2", PLATFORM_ADMIN)
NATIVE_ADMIN = Actor(sub="sub-admin-native", groups=frozenset({PLATFORM_ADMIN}))
PARAMS = {"campaignId": "camp-1", "bundleId": BID, "version": VER, "packageId": "BMS", "wave": "1"}
USER_ROUTES = [(m, r, g) for m, r, g in api.MUTATING_ROUTES if g != api.RUNNER]
RUNNER_ROUTES = [(m, r, g) for m, r, g in api.MUTATING_ROUTES if g == api.RUNNER]


@pytest.fixture
def self_ok(deps):
    deps.admin_self_approval = True
    return deps


def _requested_campaign(deps, requester=ADMIN):
    deps.campaigns.seed(campaign_row("CREATED"))
    deps.assignments.append("camp-1", 1, ["MER00000000000101", "MER00000000000102"])
    t.request_start(deps, requester, "camp-1")


def _requested_bundle(deps, requester=ADMIN):
    deps.bundles.seed(bundle_row("QA"))
    t.request_promotion(deps, requester, BID, VER)


def _system_halted(deps):
    deps.campaigns.seed(campaign_row("HALTED", haltHistory=[{"wave": 1, "kind": "SYSTEM", "decidedAtMs": 1,
                                                              "reason": "failureRate"}]))
    deps.assignments.append("camp-1", 1, ["MER00000000000101"])


# ── Routes ───────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("method,resource,groups", USER_ROUTES, ids=[f"{m} {r}" for m, r, _ in USER_ROUTES])
def test_admin_passes_the_group_check_on_every_user_route(deps, monkeypatch, method, resource, groups):
    """The admin is never refused FORBIDDEN/NOT_FEDERATED (state refusals are fine: the rows are arbitrary)."""
    monkeypatch.setattr(api, "_deps", deps)
    deps.bundles.seed(bundle_row("QA"))
    deps.campaigns.seed(campaign_row("CREATED"))
    resp = api.handler(api_event(method, resource, ADMIN, path_params=PARAMS, body={}), None)
    assert resp["statusCode"] != 403, resp


@pytest.mark.parametrize("method,resource", [r[:2] for r in api.READ_ROUTES])
def test_admin_reads_every_read_route(deps, monkeypatch, method, resource):
    monkeypatch.setattr(api, "_deps", deps)
    resp = api.handler(api_event(method, resource, ADMIN, path_params=PARAMS), None)
    assert resp["statusCode"] != 403, resp


@pytest.mark.parametrize("method,resource,groups", USER_ROUTES[:3] + [r for r in USER_ROUTES if "approval" in r[1]])
def test_native_admin_refused_not_federated(deps, monkeypatch, method, resource, groups):
    monkeypatch.setattr(api, "_deps", deps)
    resp = api.handler(api_event(method, resource, NATIVE_ADMIN, path_params=PARAMS, body={}), None)
    assert resp["statusCode"] == 403 and json.loads(resp["body"])["error"] == "NOT_FEDERATED"


def test_native_admin_refused_on_reads(deps, monkeypatch):
    monkeypatch.setattr(api, "_deps", deps)
    resp = api.handler(api_event("GET", f"{api.P}/campaigns", NATIVE_ADMIN), None)
    assert resp["statusCode"] == 403 and json.loads(resp["body"])["error"] == "NOT_FEDERATED"


@pytest.mark.parametrize("method,resource,groups", RUNNER_ROUTES)
def test_admin_refused_on_sil_runner_routes(deps, monkeypatch, method, resource, groups):
    """An admin promoting a release must not be able to record the SiL pass that gates it."""
    monkeypatch.setattr(api, "_deps", deps)
    resp = api.handler(api_event(method, resource, ADMIN, path_params=PARAMS, body={}), None)
    assert resp["statusCode"] == 403 and json.loads(resp["body"])["error"] == "NOT_RUNNER"
    assert signed_messages(deps) == []


def test_admin_group_check_direct():
    ap.require_group(ADMIN, {ap.SW_RELEASE_MANAGER})
    ap.require_group(ADMIN, {ap.OTA_CAMPAIGN_OPERATOR})
    with pytest.raises(ap.Forbidden) as e:
        ap.require_group(user("sub-viewer", "fleet-viewer"), {ap.SW_RELEASE_MANAGER})
    assert e.value.code == "FORBIDDEN"


# ── Self-approval ────────────────────────────────────────────────────────────


def test_admin_self_approves_start_with_setting_on(self_ok):
    deps = self_ok
    _requested_campaign(deps)
    approval = t.approve_start(deps, ADMIN, "camp-1")
    row = deps.campaigns.item(campaignId="camp-1")
    assert row["status"] == "RUNNING"
    assert row["startApproval"]["selfApproved"] is True and approval["selfApproved"] is True
    assert row["startApproval"]["approverGroups"] == [PLATFORM_ADMIN]


def test_admin_self_approval_refused_with_setting_off(deps):
    assert deps.admin_self_approval is False, "the code default keeps the strict two-person rule"
    _requested_campaign(deps)
    with pytest.raises(ap.ApprovalRefused) as e:
        t.approve_start(deps, ADMIN, "camp-1")
    assert e.value.code == "SAME_SUB"
    assert deps.campaigns.item(campaignId="camp-1")["status"] == "START_REQUESTED"
    assert signed_messages(deps) == []


def test_setting_must_be_exactly_true(self_ok):
    deps = self_ok
    deps.admin_self_approval = "true"   # a truthy non-bool must not enable it
    _requested_campaign(deps)
    with pytest.raises(ap.ApprovalRefused) as e:
        t.approve_start(deps, ADMIN, "camp-1")
    assert e.value.code == "SAME_SUB"


def test_non_admin_self_approval_still_refused_with_setting_on(self_ok):
    deps = self_ok
    deps.campaigns.seed(campaign_row("CREATED"))
    deps.assignments.append("camp-1", 1, ["MER00000000000101", "MER00000000000102"])
    t.request_start(deps, OPERATOR_A, "camp-1")
    with pytest.raises(ap.ApprovalRefused) as e:
        t.approve_start(deps, OPERATOR_A, "camp-1")
    assert e.value.code == "SAME_SUB"
    assert signed_messages(deps) == []


def test_persona_sharing_admins_federated_identity_still_refused(self_ok):
    """The exemption follows the approver being an admin, not the requester: an operator who shares the admin's
    federated identity can't approve the admin's request."""
    deps = self_ok
    _requested_campaign(deps)
    twin = user("sub-other", ap.OTA_CAMPAIGN_OPERATOR, fed=f"fed-{ADMIN.sub}")
    with pytest.raises(ap.ApprovalRefused) as e:
        t.approve_start(deps, twin, "camp-1")
    assert e.value.code == "SAME_FEDERATED_IDENTITY"


def test_admin_approving_someone_else_is_not_self_approved(self_ok):
    deps = self_ok
    _requested_campaign(deps, requester=OPERATOR_A)
    approval = t.approve_start(deps, ADMIN, "camp-1")
    assert approval["selfApproved"] is False and approval["approverGroups"] == [PLATFORM_ADMIN]


def test_two_person_approval_records_self_approved_false(deps):
    _requested_campaign(deps, requester=OPERATOR_A)
    approval = t.approve_start(deps, ADMIN_B, "camp-1")
    assert approval["selfApproved"] is False


def test_admin_self_approval_still_needs_unchanged_content(self_ok):
    deps = self_ok
    _requested_campaign(deps)
    row = dict(deps.campaigns.item(campaignId="camp-1"))
    row["watchWindowMs"] = int(row["watchWindowMs"]) + 1   # content edited behind the request's back
    deps.campaigns.seed(row)
    with pytest.raises(ap.ApprovalRefused) as e:
        t.approve_start(deps, ADMIN, "camp-1")
    assert e.value.code == "CONTENT_CHANGED"


def test_admin_self_promotion_passes_two_person_then_sil_gate_applies(self_ok):
    deps = self_ok
    deps.bundles.seed(bundle_row("QA", silResults=[]))
    t.request_promotion(deps, ADMIN, BID, VER)
    with pytest.raises(ap.PromotionRefused) as e:
        t.approve_promotion(deps, ADMIN, BID, VER)
    assert e.value.code == "NO_SIL_PASS", "self-approval is not a way around S5"
    assert signed_messages(deps) == []


def test_admin_self_approves_promotion_with_sil_pass(self_ok):
    deps = self_ok
    _requested_bundle(deps)
    approval = t.approve_promotion(deps, ADMIN, BID, VER)
    row = deps.bundles.item(bundleId=BID, version=VER)
    assert row["status"] == "PROD" and row["promotionApproval"]["selfApproved"] is True
    assert approval["selfApproved"] is True


def test_admin_self_approves_system_halt_resume(self_ok):
    deps = self_ok
    _system_halted(deps)
    t.request_resume(deps, ADMIN, "camp-1")
    approval = t.approve_resume(deps, ADMIN, "camp-1")
    row = deps.campaigns.item(campaignId="camp-1")
    assert row["status"] == "RUNNING" and row["resumeApprovals"][-1]["selfApproved"] is True
    assert approval["selfApproved"] is True


def test_admin_self_resume_refused_with_setting_off(deps):
    _system_halted(deps)
    t.request_resume(deps, ADMIN, "camp-1")
    with pytest.raises(ap.ApprovalRefused) as e:
        t.approve_resume(deps, ADMIN, "camp-1")
    assert e.value.code == "SAME_SUB"


def test_admin_self_approves_extension(self_ok):
    deps = self_ok
    _running(deps, wave2_ready=False)
    s.request_extension(deps, ADMIN, "camp-1", 1, FIRST_NOT_BEFORE + 10 * DAY_MS)
    out = s.approve_extension(deps, ADMIN, "camp-1", 1)
    stored = deps.campaigns.item(campaignId="camp-1")["extensionApprovals"]["1"]
    assert stored["selfApproved"] is True and out["selfApproved"] is True


def test_admin_self_extension_refused_with_setting_off(deps):
    _running(deps, wave2_ready=False)
    s.request_extension(deps, ADMIN, "camp-1", 1, FIRST_NOT_BEFORE + 10 * DAY_MS)
    with pytest.raises(ap.ApprovalRefused) as e:
        s.approve_extension(deps, ADMIN, "camp-1", 1)
    assert e.value.code == "SAME_SUB"
    assert signed_messages(deps) == []


def test_check_approval_returns_false_for_two_people():
    req = ap.make_request(RELEASE_A, "h" * 64, 1)
    assert ap.check_approval(req, ADMIN, "h" * 64, admin_self_approval=True) is False


# ── Audit line and deployment setting ────────────────────────────────────────


def _audit_lines(caplog):
    lines = [json.loads(r.getMessage()) for r in caplog.records if r.getMessage().startswith("{")]
    return [ln for ln in lines if ln.get("event") == "ota_mutation"]


def test_audit_line_marks_self_approval(self_ok, monkeypatch, caplog):
    deps = self_ok
    monkeypatch.setattr(api, "_deps", deps)
    _requested_campaign(deps)
    with caplog.at_level(logging.INFO, logger=api.__name__):
        resp = api.handler(api_event("POST", f"{api.P}/campaigns/{{campaignId}}/start-approval", ADMIN,
                                     path_params=PARAMS), None)
    assert resp["statusCode"] == 200, resp
    assert _audit_lines(caplog)[-1]["self_approved"] is True


def test_audit_line_self_approved_false_otherwise(deps, monkeypatch, caplog):
    monkeypatch.setattr(api, "_deps", deps)
    _requested_campaign(deps, requester=OPERATOR_A)
    with caplog.at_level(logging.INFO, logger=api.__name__):
        api.handler(api_event("POST", f"{api.P}/campaigns/{{campaignId}}/start-approval", ADMIN,
                              path_params=PARAMS), None)
    assert _audit_lines(caplog)[-1]["self_approved"] is False


@pytest.mark.parametrize("env,expected", [({"OTA_ADMIN_SELF_APPROVAL": "true"}, True),
                                          ({"OTA_ADMIN_SELF_APPROVAL": "True"}, False),
                                          ({"OTA_ADMIN_SELF_APPROVAL": "1"}, False),
                                          ({"OTA_ADMIN_SELF_APPROVAL": "false"}, False), ({}, False)])
def test_env_setting_on_only_when_exactly_true(env, expected):
    assert api.admin_self_approval_setting(env) is expected


def test_deps_builder_uses_the_setting_helper():
    """The helper must read the Lambda environment: the earlier source check here pinned
    ``admin_self_approval_setting(env)``, where ``env`` is the required-config dict that never holds the setting
    (always off on staging, prompt 275). The behaviour is pinned in
    test_two_signing_keys.test_production_deps_read_the_self_approval_setting."""
    import inspect  # noqa: PLC0415
    assert "admin_self_approval=admin_self_approval_setting(os.environ)" in inspect.getsource(api)


def test_admin_with_other_sub_sharing_federated_identity(self_ok):
    """Two pool accounts for one person: an admin approver with another sub but the requester's federated identity
    is a self-approval (setting on), refused SAME_FEDERATED_IDENTITY with the setting off."""
    deps = self_ok
    _requested_campaign(deps)
    twin_admin = user("sub-admin-twin", PLATFORM_ADMIN, fed=f"fed-{ADMIN.sub}")
    assert t.approve_start(deps, twin_admin, "camp-1")["selfApproved"] is True


def test_admin_twin_refused_with_setting_off(deps):
    _requested_campaign(deps)
    twin_admin = user("sub-admin-twin", PLATFORM_ADMIN, fed=f"fed-{ADMIN.sub}")
    with pytest.raises(ap.ApprovalRefused) as e:
        t.approve_start(deps, twin_admin, "camp-1")
    assert e.value.code == "SAME_FEDERATED_IDENTITY"
