# SPDX-License-Identifier: Apache-2.0
"""D31 channel binding (C1.1): decode what the OTA key signed, not just that it signed.

DEV/QA ``publish_rc`` signs one manifest and one software header per target, all with the publish
channel. Only ``approve_promotion`` signs PROD manifests/headers, over the tested rc target set. No
other route signs PROD-channel manifest or header bytes.
"""
from __future__ import annotations

import copy
import hashlib
import json

import pytest

import services.ota.api as api
from services.ota import transitions as t
from services.ota.approvals import ELIGIBLE_APPROVER_GROUPS
from services.ota.tests.fakes import signed_messages
from services.ota.tests.fakes import (
    HEADER_MAGIC,
    RELEASE_A,
    RELEASE_B,
    TARGETS,
    api_event,
    assert_channel_publish_signed,
    bundle_row,
    campaign_row,
    decode_signed,
    prod_signed,
    user,
)

BID, VER = "meridian-m1", "5.0.0-rc"
CHANNEL_CODE = {"DEV": 1, "QA": 2, "PROD": 3}


# ── Helper self-tests (green): the decoder sees the channel the reviewer's mutation changes ──


def _header(channel: str, block_id: int = 1) -> bytes:
    fixed = (HEADER_MAGIC + (1).to_bytes(2, "big") + block_id.to_bytes(2, "big") + (2001000).to_bytes(4, "big")
             + (7).to_bytes(4, "big") + bytes([CHANNEL_CODE[channel], 0, 0, 0]))
    return fixed + b"\x11" * 32


def _signed_set(manifest_channel: str, header_channel: str, targets=TARGETS) -> list[bytes]:
    headers = [_header(header_channel, i + 1) for i in range(len(targets))]
    manifest = {"bundleId": BID, "bundleVersion": VER, "model": "meridian-m1", "channel": manifest_channel,
                "targets": [{"targetId": x["targetId"], "fromVersion": x["fromVersion"], "toVersion": x["toVersion"],
                             "hardwareIds": []} for x in targets],
                "artifacts": [{"targetId": x["targetId"], "headerSha256": hashlib.sha256(h).hexdigest()}
                              for x, h in zip(targets, headers)]}
    return [json.dumps(manifest).encode()] + headers


def test_helper_accepts_a_correct_qa_publish():
    assert_channel_publish_signed(_signed_set("QA", "QA"), "QA", BID, TARGETS)
    assert prod_signed(_signed_set("QA", "QA")) == []


@pytest.mark.parametrize("manifest_channel,header_channel", [("PROD", "QA"), ("QA", "PROD"), ("PROD", "PROD")],
                         ids=["manifest-prod", "headers-prod", "both-prod"])
def test_helper_catches_the_review_mutation_qa_publish_signed_prod(manifest_channel, header_channel):
    """Review W3 mutation: ``publish_rc(..., "QA")`` signs with ``channel = PROD``."""
    msgs = _signed_set(manifest_channel, header_channel)
    with pytest.raises(AssertionError):
        assert_channel_publish_signed(msgs, "QA", BID, TARGETS)
    assert prod_signed(msgs)


def test_helper_catches_a_target_set_change_and_unbound_headers():
    with pytest.raises(AssertionError):
        assert_channel_publish_signed(_signed_set("PROD", "PROD", TARGETS[:1]), "PROD", BID, TARGETS)
    msgs = _signed_set("PROD", "PROD")
    msgs[1] = _header("PROD", 9)  # a header the manifest does not list
    with pytest.raises(AssertionError):
        assert_channel_publish_signed(msgs, "PROD", BID, TARGETS)


def test_helper_refuses_unknown_signed_bytes():
    with pytest.raises(Exception):
        decode_signed(b"\x00not-a-signed-thing")


# ── Transitions (red until T3.5x implementation) ─────────────────────────────


@pytest.mark.parametrize("start,channel", [("DRAFT", "DEV"), ("DRAFT", "QA"), ("DEV", "QA")])
def test_publish_rc_signs_manifest_and_headers_with_the_publish_channel(deps, start, channel):
    deps.bundles.seed(bundle_row(start))
    t.publish_rc(deps, RELEASE_A, BID, VER, channel)
    assert_channel_publish_signed(deps.signer.messages, channel, BID, TARGETS)
    assert prod_signed(deps.signer.messages) == []


def test_request_promotion_signs_nothing(deps):
    deps.bundles.seed(bundle_row("QA"))
    t.request_promotion(deps, RELEASE_A, BID, VER)
    assert signed_messages(deps) == []


def test_approve_promotion_signs_one_prod_manifest_over_the_tested_target_set(deps):
    rc = bundle_row("QA")
    deps.bundles.seed(rc)
    t.request_promotion(deps, RELEASE_A, BID, VER)
    assert signed_messages(deps) == []
    t.approve_promotion(deps, RELEASE_B, BID, VER)
    assert_channel_publish_signed(deps.signer.messages, "PROD", BID, rc["targets"])


def test_approve_promotion_refused_signs_nothing(deps):
    """S4 refusal (requester approves) must not leave PROD bytes signed."""
    deps.bundles.seed(bundle_row("QA"))
    t.request_promotion(deps, RELEASE_A, BID, VER)
    with pytest.raises(t.OtaRefused):
        t.approve_promotion(deps, RELEASE_A, BID, VER)
    assert signed_messages(deps) == []


# ── Every other route: no PROD manifest or header ────────────────────────────

_PROMOTION_APPROVAL = ("POST", f"{api.P}/bundles/{{bundleId}}/versions/{{version}}/promotion-approval")
_PARAMS = {"campaignId": "camp-1", "bundleId": BID, "version": VER, "packageId": "BMS", "wave": "1"}


def _authorized(groups) -> list:
    if groups == api.RUNNER:
        from services.ota.tests.fakes import RUNNER
        return [RUNNER]
    return [user(f"sub-{g}", g) for g in sorted(groups)] or [user("sub-any", *ELIGIBLE_APPROVER_GROUPS)]


@pytest.mark.parametrize("method,resource,groups",
                         [r for r in api.MUTATING_ROUTES if (r[0], r[1]) != _PROMOTION_APPROVAL],
                         ids=lambda x: str(x) if isinstance(x, str) else "")
@pytest.mark.parametrize("bundle_status", ["DRAFT", "QA", "PROD_REQUESTED"])
@pytest.mark.parametrize("body_channel", ["QA", "PROD"])
def test_no_other_route_signs_prod_manifest_or_header(deps, method, resource, groups, bundle_status, body_channel):
    deps.bundles.seed(bundle_row(bundle_status, promotionRequest={"sub": RELEASE_A.sub, "federatedIds": ["fed-x"],
                                                                  "contentHash": "x", "requestedAtMs": 1}))
    deps.campaigns.seed(campaign_row("START_REQUESTED"))
    for actor in _authorized(groups):
        body = {"channel": body_channel, "bundleId": BID, "version": VER, "targets": copy.deepcopy(TARGETS)}
        api.handler(api_event(method, resource, actor, path_params=_PARAMS, body=body), None)
    assert prod_signed(deps.signer.messages) == [], f"{method} {resource} signed PROD manifest/header bytes"


# ── Publish route: body channel is passed exactly, never case-folded or widened to PROD (D31) ──

_PUBLISH = f"{api.P}/bundles/{{bundleId}}/versions/{{version}}/publish"


@pytest.mark.parametrize("start", ["DRAFT", "QA"])
@pytest.mark.parametrize("body_channel", ["PROD", "prod", "STAGING", "qa"])
def test_publish_route_refuses_non_rc_channel_and_signs_nothing(deps, monkeypatch, start, body_channel):
    monkeypatch.setattr(api, "_deps", deps)
    deps.bundles.seed(bundle_row(start))
    before = deps.bundles.item(bundleId=BID, version=VER)
    resp = api.handler(api_event("POST", _PUBLISH, RELEASE_A, path_params=_PARAMS, body={"channel": body_channel}),
                       None)
    assert resp["statusCode"] in (400, 409)
    assert deps.bundles.item(bundleId=BID, version=VER) == before
    assert signed_messages(deps) == []


def test_publish_route_qa_control_leg_signs_qa(deps, monkeypatch):
    monkeypatch.setattr(api, "_deps", deps)
    deps.bundles.seed(bundle_row("DRAFT"))
    resp = api.handler(api_event("POST", _PUBLISH, RELEASE_A, path_params=_PARAMS, body={"channel": "QA"}), None)
    assert resp["statusCode"] == 200
    assert deps.bundles.item(bundleId=BID, version=VER)["status"] == "QA"
    assert_channel_publish_signed(deps.signer.messages, "QA", BID, TARGETS)
