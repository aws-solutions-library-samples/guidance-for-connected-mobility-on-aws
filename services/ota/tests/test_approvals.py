# SPDX-License-Identifier: Apache-2.0
"""S4 two-person rule, S5 SiL gate, S16 content-hash and federated-identity binding."""
from __future__ import annotations

import copy

import pytest

from services.ota import approvals as ap
from services.ota import transitions as t
from services.ota.tests.fakes import signed_messages
from services.ota.tests.fakes import (
    MANIFEST_RC,
    OPERATOR_A,
    OPERATOR_B,
    OUTSIDER,
    RELEASE_A,
    RELEASE_B,
    TARGETS,
    bundle_row,
    campaign_row,
    sil_pass,
    user,
)

BID, VER = "meridian-m1", "5.0.0-rc"


def _requested_bundle(deps, **over):
    deps.bundles.seed(bundle_row("QA", **over))
    t.request_promotion(deps, RELEASE_A, BID, VER)


def _requested_campaign(deps):
    deps.campaigns.seed(campaign_row("CREATED"))
    deps.assignments.append("camp-1", 1, ["MER00000000000101", "MER00000000000102"])
    t.request_start(deps, OPERATOR_A, "camp-1")


# ── S4 ───────────────────────────────────────────────────────────────────────


def test_s4_requester_cannot_approve_own_promotion(deps):
    _requested_bundle(deps)
    with pytest.raises(ap.ApprovalRefused) as e:
        t.approve_promotion(deps, RELEASE_A, BID, VER)
    assert e.value.code == "SAME_SUB"
    assert deps.bundles.item(bundleId=BID, version=VER)["status"] == "PROD_REQUESTED"


def test_s4_requester_cannot_approve_own_start(deps):
    _requested_campaign(deps)
    with pytest.raises(ap.ApprovalRefused) as e:
        t.approve_start(deps, OPERATOR_A, "camp-1")
    assert e.value.code == "SAME_SUB"
    assert deps.campaigns.item(campaignId="camp-1")["status"] == "START_REQUESTED"
    assert signed_messages(deps) == []


def test_s4_approver_outside_eligible_groups_refused(deps):
    _requested_campaign(deps)
    with pytest.raises(ap.ApprovalRefused) as e:
        t.approve_start(deps, OUTSIDER, "camp-1")
    assert e.value.code == "NOT_ELIGIBLE"


def test_s4_either_persona_may_approve_the_other(deps):
    """D19: a release manager may approve an operator's start."""
    _requested_campaign(deps)
    t.approve_start(deps, RELEASE_B, "camp-1")
    assert deps.campaigns.item(campaignId="camp-1")["status"] == "RUNNING"


def test_s4_check_approval_unit():
    req = {"sub": "a", "federatedIds": ["fed-a"], "contentHash": "h", "requestedAtMs": 1}
    with pytest.raises(ap.ApprovalRefused):
        ap.check_approval(req, user("a", ap.OTA_CAMPAIGN_OPERATOR, fed="fed-other"), "h")
    ap.check_approval(req, user("b", ap.OTA_CAMPAIGN_OPERATOR), "h")


# ── S5 ───────────────────────────────────────────────────────────────────────


def test_s5_sil_pass_for_other_manifest_digest_refused(deps):
    _requested_bundle(deps, silResults=sil_pass("cc" * 32))
    with pytest.raises(ap.PromotionRefused) as e:
        t.approve_promotion(deps, RELEASE_B, BID, VER)
    assert e.value.code == "NO_SIL_PASS"
    assert deps.bundles.item(bundleId=BID, version=VER)["status"] == "PROD_REQUESTED"
    assert len(deps.signer.messages) == 0, "PROD signing happens only after S5 passes"


def test_s5_pass_missing_required_suite_refused(deps):
    _requested_bundle(deps, silResults=sil_pass(MANIFEST_RC, suites=("happy-path", "power-loss")))
    with pytest.raises(ap.PromotionRefused) as e:
        t.approve_promotion(deps, RELEASE_B, BID, VER)
    assert e.value.code == "SUITE_MISSING"


def test_s5_latest_result_failed_refused(deps):
    results = sil_pass(MANIFEST_RC) + [{"manifestSha256": MANIFEST_RC, "suite": "power-loss", "suiteCommit": "c0ffee1",
                                        "passed": False, "recordedAtMs": 9_999_999_999_999}]
    bundle = bundle_row("PROD_REQUESTED", silResults=results)
    with pytest.raises(ap.PromotionRefused) as e:
        ap.check_sil_gate(bundle, TARGETS, deps.gate_config)
    assert e.value.code == "SUITE_FAILED"


def test_s5_suite_commit_not_allowed_refused(deps):
    results = [dict(r, suiteCommit="deadbee") for r in sil_pass(MANIFEST_RC)]
    with pytest.raises(ap.PromotionRefused) as e:
        ap.check_sil_gate(bundle_row("PROD_REQUESTED", silResults=results), TARGETS, deps.gate_config)
    assert e.value.code == "SUITE_COMMIT_NOT_ALLOWED"


def test_s5_prod_target_set_differs_from_tested_refused(deps):
    prod = copy.deepcopy(TARGETS)
    prod[0]["sha256"] = "99" * 32
    with pytest.raises(ap.PromotionRefused) as e:
        ap.check_sil_gate(bundle_row("PROD_REQUESTED"), prod, deps.gate_config)
    assert e.value.code == "TARGETS_DIFFER"


def test_s5_full_pass_accepted(deps):
    ap.check_sil_gate(bundle_row("PROD_REQUESTED"), copy.deepcopy(TARGETS), deps.gate_config)


# ── S16 ──────────────────────────────────────────────────────────────────────


def test_s16_edit_after_approval_request_then_start_refused(deps):
    _requested_campaign(deps)
    # The requester widens the cohort after requesting; the stored content hash no longer matches.
    deps.campaigns.seed(dict(deps.campaigns.item(campaignId="camp-1"),
                             cohort={"model": "meridian-m1", "region": "*", "currentVersions": {}, "vins": []}))
    with pytest.raises(ap.ApprovalRefused) as e:
        t.approve_start(deps, OPERATOR_B, "camp-1")
    assert e.value.code == "CONTENT_CHANGED"
    assert signed_messages(deps) == []


def test_s16_edit_through_route_invalidates_request(deps):
    _requested_campaign(deps)
    t.update_campaign(deps, OPERATOR_A, "camp-1", {"thresholds": {"maxFailureRate": "0.5", "maxCriticalEvents": 9,
                                                                  "minTerminal": 1}})
    with pytest.raises((ap.ApprovalRefused, t.TransitionRefused)):
        t.approve_start(deps, OPERATOR_B, "camp-1")
    assert deps.campaigns.item(campaignId="camp-1")["status"] != "RUNNING"


def test_s16_content_hash_changes_with_every_bound_field():
    base = campaign_row("CREATED")
    h = ap.campaign_content_hash(base)
    for field, value in [("manifestSha256", "dd" * 32), ("cohort", {"vins": ["X"]}), ("waves", []),
                         ("rules", {}), ("thresholds", {}), ("watchWindowMs", 1), ("includeLateJoiners", True)]:
        assert ap.campaign_content_hash(dict(base, **{field: value})) != h, field
    assert ap.campaign_content_hash(dict(reversed(list(base.items())))) == h


def test_s16_same_federated_identity_with_other_sub_refused(deps):
    _requested_campaign(deps)
    twin = user("sub-op-a-second-pool-user", ap.OTA_CAMPAIGN_OPERATOR, fed="fed-sub-op-a")
    with pytest.raises(ap.ApprovalRefused) as e:
        t.approve_start(deps, twin, "camp-1")
    assert e.value.code == "SAME_FEDERATED_IDENTITY"


def test_s16_non_federated_approver_refused(deps):
    _requested_campaign(deps)
    local = ap.Actor(sub="local-user", groups=frozenset({ap.OTA_CAMPAIGN_OPERATOR}), federated_ids=frozenset())
    with pytest.raises(ap.ApprovalRefused) as e:
        t.approve_start(deps, local, "camp-1")
    assert e.value.code == "NOT_FEDERATED"


def _system_halted(deps):
    deps.campaigns.seed(campaign_row("HALTED", haltHistory=[{"wave": 1, "kind": "SYSTEM", "decidedAtMs": 1,
                                                              "reason": "failureRate"}]))
    deps.assignments.append("camp-1", 1, ["MER00000000000101"])


def test_s16_resume_of_system_halt_alone_refused(deps):
    _system_halted(deps)
    with pytest.raises(t.TransitionRefused) as e:
        t.resume_campaign(deps, OPERATOR_A, "camp-1")
    assert e.value.code == "SYSTEM_HALT_NEEDS_APPROVAL"
    assert deps.campaigns.item(campaignId="camp-1")["status"] == "HALTED"
    assert signed_messages(deps) == []


def test_s16_resume_of_system_halt_self_approval_refused(deps):
    _system_halted(deps)
    t.request_resume(deps, OPERATOR_A, "camp-1")
    with pytest.raises(ap.ApprovalRefused):
        t.approve_resume(deps, OPERATOR_A, "camp-1")
    assert deps.campaigns.item(campaignId="camp-1")["status"] == "HALTED"


def test_s16_resume_of_system_halt_with_second_person(deps):
    _system_halted(deps)
    t.request_resume(deps, OPERATOR_A, "camp-1")
    t.approve_resume(deps, OPERATOR_B, "camp-1")
    row = deps.campaigns.item(campaignId="camp-1")
    assert row["status"] == "RUNNING"
    assert row["resumeApprovals"][-1]["sub"] == OPERATOR_B.sub
