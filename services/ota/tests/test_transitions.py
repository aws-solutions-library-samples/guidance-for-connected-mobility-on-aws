# SPDX-License-Identifier: Apache-2.0
"""Bundle and campaign state transitions: every legal edge, illegal edges refused by a conditional write."""
from __future__ import annotations

import json
from decimal import Decimal

import pytest

from services.ota import transitions as t
from services.ota.tests.fakes import signed_messages
from services.ota.tests.fakes import (
    ARTIFACT_HOST,
    OPERATOR_A,
    OPERATOR_B,
    RELEASE_A,
    RELEASE_B,
    TARGETS,
    bundle_row,
    catalog_row,
    campaign_body,
    campaign_row,
)

BID, VER = "meridian-m1", "5.0.0-rc"


def _last_write_is_conditional_on_status(table) -> None:
    assert table.writes, "transition wrote nothing"
    cond = table.writes[-1]["ConditionExpression"]
    assert cond, "transition write carried no ConditionExpression"


# ── Bundles: legal ───────────────────────────────────────────────────────────


def _draft_body(**over) -> dict:
    row = bundle_row("DRAFT")
    body = {"bundleId": BID, "version": VER, "targets": row["targets"], "installOrder": ["ZCU_FRONT", "BMS"],
            "rollbackPolicy": "perTarget", "model": row["model"]}
    body.update(over)
    return body


def test_bundle_create_draft(deps):
    t.create_bundle_draft(deps, RELEASE_A, _draft_body())
    row = deps.bundles.item(bundleId=BID, version=VER)
    assert row["status"] == t.BUNDLE_DRAFT
    assert (row["installOrder"], row["rollbackPolicy"]) == (["ZCU_FRONT", "BMS"], "perTarget")
    assert "attribute_not_exists" in deps.bundles.writes[-1]["ConditionExpression"]


def test_bundle_create_draft_twice_refused(deps):
    deps.bundles.seed(bundle_row("DRAFT"))
    with pytest.raises(t.TransitionRefused):
        t.create_bundle_draft(deps, RELEASE_A, _draft_body())


@pytest.mark.parametrize("over", [
    {"installOrder": None}, {"installOrder": ["BMS"]}, {"installOrder": ["BMS", "BMS"]},
    {"installOrder": ["BMS", "ZCU_FRONT", "EXTRA"]}, {"installOrder": ["BMS", "OTHER"]}, {"installOrder": "BMS"},
    {"rollbackPolicy": None}, {"rollbackPolicy": "PerTarget"}, {"rollbackPolicy": "none"},
    {"targets": []},
])
def test_bundle_create_draft_refuses_what_the_car_parser_refuses(deps, over):
    with pytest.raises(t.OtaRefused) as e:
        t.create_bundle_draft(deps, RELEASE_A, _draft_body(**over))
    assert e.value.code == "INVALID_BODY"
    assert deps.bundles.writes == []


def test_bundle_create_draft_refuses_duplicate_target_ids(deps):
    targets = bundle_row("DRAFT")["targets"]
    with pytest.raises(t.OtaRefused):
        t.create_bundle_draft(deps, RELEASE_A, _draft_body(targets=[targets[0], dict(targets[0])],
                                                             installOrder=["BMS", "BMS"]))
    assert deps.bundles.writes == []


@pytest.mark.parametrize("start,channel", [("DRAFT", "DEV"), ("DRAFT", "QA"), ("DEV", "QA")])
def test_bundle_publish_rc(deps, start, channel):
    deps.bundles.seed(bundle_row(start))
    t.publish_rc(deps, RELEASE_A, BID, VER, channel)
    row = deps.bundles.item(bundleId=BID, version=VER)
    assert row["status"] == channel and row["channel"] == channel
    _last_write_is_conditional_on_status(deps.bundles)
    assert deps.signer.messages, "rc publish must sign the channel manifest (D26 C1.1)"


def test_bundle_publish_rc_manifest_carries_order_policy_host_and_ranges(deps):
    deps.bundles.seed(bundle_row("DRAFT", installOrder=["ZCU_FRONT", "BMS"], rollbackPolicy="perTarget"))
    t.publish_rc(deps, RELEASE_A, BID, VER, "DEV")
    release = deps.bundles.item(bundleId=BID, version=VER)["signedReleases"]["DEV"]
    m = json.loads(release["manifestBytes"])
    assert (m["installOrder"], m["rollbackPolicy"], m["artifactHost"]) == (["ZCU_FRONT", "BMS"], "perTarget",
                                                                            ARTIFACT_HOST)
    assert release["artifactHost"] == ARTIFACT_HOST
    bms = next(a for a in m["artifacts"] if a["targetId"] == "BMS")
    row = deps.catalog.item(packageId="BMS", version="2.1.0")
    assert (bms["size"], bms["rangeBytes"], bms["rangeSha256"]) == (row["size"], row["rangeBytes"],
                                                                    row["rangeSha256"])


def _publish_refused(deps, code: str) -> None:
    with pytest.raises(t.TransitionRefused) as e:
        t.publish_rc(deps, RELEASE_A, BID, VER, "DEV")
    assert e.value.code == code
    assert signed_messages(deps) == [], "nothing is signed when the manifest cannot be built"
    assert deps.bundles.item(bundleId=BID, version=VER)["status"] == "DRAFT"


@pytest.mark.parametrize("over,code", [
    ({"installOrder": ["BMS"]}, "INVALID_INSTALL_ORDER"),
    ({"installOrder": None}, "INVALID_INSTALL_ORDER"),
    ({"rollbackPolicy": None}, "INVALID_ROLLBACK_POLICY"),
])
def test_bundle_publish_refuses_row_without_order_or_policy(deps, over, code):
    deps.bundles.seed(bundle_row("DRAFT", **over))
    _publish_refused(deps, code)


@pytest.mark.parametrize("field", ["fromVersion"])
@pytest.mark.parametrize("value", [None, ""])
def test_bundle_publish_refuses_target_without_from_version(deps, field, value):
    row = bundle_row("DRAFT")
    row["targets"][0][field] = value
    deps.bundles.seed(row)
    _publish_refused(deps, "INVALID_TARGET")


@pytest.mark.parametrize("over", [
    {"hardwareIds": []}, {"size": None}, {"size": 0}, {"size": True}, {"rangeBytes": 0},
    {"rangeSha256": ["ab" * 32]}, {"rangeSha256": ["ab" * 32, "ab" * 32, "ab" * 32]},
    {"rangeSha256": ["AB" * 32, "ab" * 32]}, {"rangeSha256": None}, {"size": 4 * 1024 * 1024 + Decimal("0.5")},
])
def test_bundle_publish_refuses_catalog_row_the_car_would_refuse(deps, over):
    deps.catalog.seed(catalog_row(TARGETS[0], **over))
    deps.bundles.seed(bundle_row("DRAFT"))
    _publish_refused(deps, "INVALID_CATALOG_ROW")


def test_bundle_publish_refuses_without_artifact_host(deps):
    deps.artifact_host = ""
    deps.bundles.seed(bundle_row("DRAFT"))
    _publish_refused(deps, "NO_ARTIFACT_HOST")


def test_bundle_publish_rc_requires_rc_suffix(deps):
    deps.bundles.seed(bundle_row("DRAFT", version="5.0.0"))
    with pytest.raises(t.TransitionRefused):
        t.publish_rc(deps, RELEASE_A, BID, "5.0.0", "QA")


def test_bundle_request_promotion(deps):
    deps.bundles.seed(bundle_row("QA"))
    t.request_promotion(deps, RELEASE_A, BID, VER)
    row = deps.bundles.item(bundleId=BID, version=VER)
    assert row["status"] == t.BUNDLE_PROD_REQUESTED
    assert row["promotionRequest"]["sub"] == RELEASE_A.sub
    _last_write_is_conditional_on_status(deps.bundles)


def test_bundle_approve_promotion(deps):
    deps.bundles.seed(bundle_row("QA"))
    t.request_promotion(deps, RELEASE_A, BID, VER)
    t.approve_promotion(deps, RELEASE_B, BID, VER)
    row = deps.bundles.item(bundleId=BID, version=VER)
    assert row["status"] == t.BUNDLE_PROD
    assert row["promotionApproval"]["sub"] == RELEASE_B.sub
    _last_write_is_conditional_on_status(deps.bundles)


# ── Bundles: illegal ─────────────────────────────────────────────────────────


@pytest.mark.parametrize("fn,start,args", [
    ("publish_rc", "PROD", ("QA",)),
    ("publish_rc", "PROD_REQUESTED", ("DEV",)),
    ("publish_rc", "QA", ("DEV",)),                  # no channel downgrade
    # Security cycle 2 W4: publish_rc never signs PROD (only approve_promotion does) nor any non-enum channel.
    ("publish_rc", "DRAFT", ("PROD",)),
    ("publish_rc", "DEV", ("PROD",)),
    ("publish_rc", "QA", ("PROD",)),
    ("publish_rc", "DRAFT", ("prod",)),
    ("publish_rc", "DRAFT", ("",)),
    ("publish_rc", "DRAFT", ("STAGING",)),
    ("publish_rc", "DEV", ("qa",)),
    ("request_promotion", "DRAFT", ()),
    ("request_promotion", "DEV", ()),                # PROD only from a QA-tested rc
    ("request_promotion", "PROD", ()),
    ("approve_promotion", "QA", ()),                 # no approval without a request
    ("approve_promotion", "PROD", ()),
])
def test_bundle_illegal_transition_refused(deps, fn, start, args):
    deps.bundles.seed(bundle_row(start, promotionRequest={"sub": RELEASE_A.sub, "federatedIds": ["fed-sub-rel-a"],
                                                           "contentHash": "x", "requestedAtMs": 1}))
    with pytest.raises(t.TransitionRefused):
        getattr(t, fn)(deps, RELEASE_B, BID, VER, *args)
    assert deps.bundles.item(bundleId=BID, version=VER)["status"] == start
    assert signed_messages(deps) == []


def test_bundle_transition_race_refused_by_conditional_write(deps):
    """The row reads QA, but another writer moves it before our write: the condition must refuse."""
    deps.bundles.seed(bundle_row("QA"))
    deps.bundles.before_write = lambda tbl: tbl.seed(bundle_row("PROD"))
    with pytest.raises(t.TransitionRefused):
        t.request_promotion(deps, RELEASE_A, BID, VER)
    assert deps.bundles.item(bundleId=BID, version=VER)["status"] == "PROD"


@pytest.mark.parametrize("a,b,legal", [
    ("DRAFT", "DEV", True), ("DRAFT", "QA", True), ("DEV", "QA", True), ("QA", "PROD_REQUESTED", True),
    ("PROD_REQUESTED", "PROD", True), ("DRAFT", "PROD", False), ("QA", "PROD", False), ("PROD", "DRAFT", False),
])
def test_bundle_transition_table(a, b, legal):
    assert t.is_legal_bundle_transition(a, b) is legal


# ── Campaigns: legal ─────────────────────────────────────────────────────────


def test_campaign_create(deps):
    t.create_campaign(deps, OPERATOR_A, campaign_body())
    assert deps.campaigns.item(campaignId="camp-1")["status"] == t.CAMPAIGN_CREATED
    assert "attribute_not_exists" in deps.campaigns.writes[-1]["ConditionExpression"]


def test_campaign_request_start(deps):
    deps.campaigns.seed(campaign_row("CREATED"))
    t.request_start(deps, OPERATOR_A, "camp-1")
    row = deps.campaigns.item(campaignId="camp-1")
    assert row["status"] == t.CAMPAIGN_START_REQUESTED
    assert row["startRequest"]["sub"] == OPERATOR_A.sub and row["startRequest"]["contentHash"]
    _last_write_is_conditional_on_status(deps.campaigns)


def test_campaign_approve_start_runs_and_signs_wave_1(deps):
    deps.campaigns.seed(campaign_row("CREATED"))
    deps.assignments.append("camp-1", 1, ["MER00000000000101", "MER00000000000102"])
    t.request_start(deps, OPERATOR_A, "camp-1")
    t.approve_start(deps, OPERATOR_B, "camp-1")
    row = deps.campaigns.item(campaignId="camp-1")
    assert row["status"] == t.CAMPAIGN_RUNNING
    assert row["startApproval"]["sub"] == OPERATOR_B.sub
    assert "1" in row["authorizations"] and row["authorizations"]["1"]["wave"] == 1
    assert [r["type"] for r in deps.control.records] == ["WaveOpened"]


def test_campaign_halt(deps):
    deps.campaigns.seed(campaign_row("RUNNING"))
    t.halt_campaign(deps, OPERATOR_A, "camp-1", 1, "operator saw stalls")
    row = deps.campaigns.item(campaignId="camp-1")
    assert row["status"] == t.CAMPAIGN_HALTED
    assert row["haltHistory"][-1]["kind"] == t.HALT_OPERATOR and row["haltHistory"][-1]["sub"] == OPERATOR_A.sub
    _last_write_is_conditional_on_status(deps.campaigns)


def test_campaign_resume_operator_halt(deps):
    deps.campaigns.seed(campaign_row("HALTED", haltHistory=[{"wave": 1, "kind": "OPERATOR", "sub": OPERATOR_A.sub,
                                                              "decidedAtMs": 1}]))
    deps.assignments.append("camp-1", 1, ["MER00000000000101"])
    t.resume_campaign(deps, OPERATOR_A, "camp-1")
    row = deps.campaigns.item(campaignId="camp-1")
    assert row["status"] == t.CAMPAIGN_RUNNING
    assert row["resumeApprovals"][-1]["sub"] == OPERATOR_A.sub
    _last_write_is_conditional_on_status(deps.campaigns)


@pytest.mark.parametrize("start", ["CREATED", "START_REQUESTED", "RUNNING", "HALTED"])
def test_campaign_cancel(deps, start):
    deps.campaigns.seed(campaign_row(start))
    t.cancel_campaign(deps, OPERATOR_A, "camp-1")
    assert deps.campaigns.item(campaignId="camp-1")["status"] == t.CAMPAIGN_CANCELLED
    _last_write_is_conditional_on_status(deps.campaigns)


# ── Campaigns: illegal ───────────────────────────────────────────────────────


@pytest.mark.parametrize("fn,start,extra", [
    ("request_start", "RUNNING", ()),
    ("request_start", "CANCELLED", ()),
    ("approve_start", "CREATED", ()),            # no approval without a request
    ("approve_start", "RUNNING", ()),
    ("halt_campaign", "CREATED", (1, "x")),
    ("halt_campaign", "HALTED", (1, "x")),
    ("halt_campaign", "CANCELLED", (1, "x")),
    ("resume_campaign", "RUNNING", ()),
    ("resume_campaign", "CANCELLED", ()),
    ("cancel_campaign", "CANCELLED", ()),
])
def test_campaign_illegal_transition_refused(deps, fn, start, extra):
    deps.campaigns.seed(campaign_row(start, startRequest={"sub": OPERATOR_A.sub, "federatedIds": ["fed-sub-op-a"],
                                                          "contentHash": "x", "requestedAtMs": 1}))
    with pytest.raises(t.TransitionRefused):
        getattr(t, fn)(deps, OPERATOR_B, "camp-1", *extra)
    assert deps.campaigns.item(campaignId="camp-1")["status"] == start
    assert deps.control.records == []


def test_campaign_transition_race_refused_by_conditional_write(deps):
    deps.campaigns.seed(campaign_row("RUNNING"))
    deps.campaigns.before_write = lambda tbl: tbl.seed(campaign_row("CANCELLED"))
    with pytest.raises(t.TransitionRefused):
        t.halt_campaign(deps, OPERATOR_A, "camp-1", 1, "x")
    assert deps.campaigns.item(campaignId="camp-1")["status"] == "CANCELLED"


@pytest.mark.parametrize("a,b,legal", [
    ("CREATED", "START_REQUESTED", True), ("START_REQUESTED", "RUNNING", True), ("RUNNING", "HALTED", True),
    ("HALTED", "RUNNING", True), ("RUNNING", "CANCELLED", True), ("CREATED", "RUNNING", False),
    ("CANCELLED", "RUNNING", False), ("HALTED", "START_REQUESTED", False),
])
def test_campaign_transition_table(a, b, legal):
    assert t.is_legal_campaign_transition(a, b) is legal


# ── T5.3d: catalog-backed headers, halt/cancel on ota-control ────────────────


def _clock(deps):
    """now_ms advances by 1 per call and records how many campaign writes had committed at each read."""
    seen = []

    def now():
        seen.append((len(deps.campaigns.writes), 1_765_000_000_000 + len(seen)))
        return seen[-1][1]

    deps.now_ms = now
    return seen


@pytest.mark.parametrize("fn,start,args", [("publish_rc", "DRAFT", ("QA",)), ("approve_promotion", None, ())])
@pytest.mark.parametrize("catalog_status", [None, "PENDING"])
def test_bundle_publish_refused_without_final_catalog_row(deps, fn, start, args, catalog_status):
    from services.ota.tests.fakes import TARGETS, catalog_row
    zcu = TARGETS[1]
    del deps.catalog.items[(zcu["targetId"], zcu["toVersion"])]
    if catalog_status:
        deps.catalog.seed(catalog_row(zcu, status=catalog_status))
    if start:
        deps.bundles.seed(bundle_row(start))
    else:
        deps.bundles.seed(bundle_row("QA"))
        t.request_promotion(deps, RELEASE_A, BID, VER)
    status_before = deps.bundles.item(bundleId=BID, version=VER)["status"]
    with pytest.raises(t.TransitionRefused) as e:
        getattr(t, fn)(deps, RELEASE_B if fn == "approve_promotion" else RELEASE_A, BID, VER, *args)
    assert e.value.code == "CATALOG_ROW_MISSING"
    assert signed_messages(deps) == []
    assert deps.bundles.item(bundleId=BID, version=VER)["status"] == status_before


def test_bundle_header_fields_come_from_the_catalog_row(deps):
    from services.ota.tests.fakes import TARGETS, catalog_row
    deps.catalog.seed(catalog_row(TARGETS[0], blockId=7, rollbackCounter=11))
    deps.bundles.seed(bundle_row("DRAFT"))
    release = t.publish_rc(deps, RELEASE_A, BID, VER, "DEV")
    bms = next(h["headerBytes"] for h in release["headers"] if h["targetId"] == "BMS")
    assert int.from_bytes(bms[6:8], "big") == 7 and int.from_bytes(bms[12:16], "big") == 11


def _auth_w1(issued_at_ms: int) -> dict:
    from services.ota import ota_pb2
    msg = ota_pb2.WaveAuthorization(campaign_id="camp-1", wave=1, issued_at_ms=issued_at_ms)
    return {"wave": 1, "authorizationBytes": msg.SerializeToString(), "signatureDer": b"c2ln",
            "firstNotBeforeMs": issued_at_ms}


@pytest.mark.parametrize("stored_issued_at", [None, 1_765_000_000_000 - 5_000, 1_765_000_000_000 + 60_000],
                         ids=["no-authorization", "authorization-older-than-clock", "authorization-ahead-of-clock"])
def test_campaign_halt_publishes_wave_halted_after_the_write(deps, stored_issued_at):
    """D30: the HOLD's issuedAtMs is strictly later than every authorization stored for the wave, even when the
    signer's clock ran ahead of this Lambda's; one conditional write stores it, then WaveHalted is published."""
    auths = {} if stored_issued_at is None else {"1": _auth_w1(stored_issued_at)}
    deps.campaigns.seed(campaign_row("RUNNING", authorizations=auths))
    _clock(deps)
    published_after = []
    deps.control.publish = lambda rec: (published_after.append(len(deps.campaigns.writes)),
                                        deps.control.records.append(rec))
    entry = t.halt_campaign(deps, OPERATOR_A, "camp-1", 1, "operator saw stalls")
    assert published_after == [1], "WaveHalted must follow exactly one committed halt write"
    (rec,) = deps.control.records
    assert rec == {"type": "WaveHalted", "key": "camp-1#1#HALT", "campaignId": "camp-1", "wave": 1,
                   "decidedAtMs": entry["decidedAtMs"], "holdIssuedAtMs": entry["holdIssuedAtMs"]}
    if stored_issued_at is not None:
        assert rec["holdIssuedAtMs"] > stored_issued_at
    assert rec["holdIssuedAtMs"] >= rec["decidedAtMs"]
    stored = deps.campaigns.item(campaignId="camp-1")["haltHistory"][-1]
    assert stored["holdIssuedAtMs"] == rec["holdIssuedAtMs"]


def test_campaign_halt_refused_when_an_authorization_is_stored_after_the_read(deps):
    """An authorization stored between the halt's read and write could be newer than the HOLD: the write refuses."""
    deps.campaigns.seed(campaign_row("RUNNING", authorizations={"1": _auth_w1(1_765_000_000_000)}))
    deps.campaigns.before_write = lambda tbl: tbl.seed(campaign_row(
        "RUNNING", authorizations={"1": _auth_w1(1_765_000_000_000 + 90_000)}))
    with pytest.raises(t.TransitionRefused):
        t.halt_campaign(deps, OPERATOR_A, "camp-1", 1, "x")
    assert deps.control.records == []
    assert deps.campaigns.item(campaignId="camp-1")["status"] == t.CAMPAIGN_RUNNING


def test_campaign_halt_refused_write_publishes_nothing(deps):
    deps.campaigns.seed(campaign_row("RUNNING"))
    deps.campaigns.force_condition_failure = True
    with pytest.raises(t.TransitionRefused):
        t.halt_campaign(deps, OPERATOR_A, "camp-1", 1, "x")
    assert deps.control.records == []
    assert deps.campaigns.item(campaignId="camp-1")["status"] == t.CAMPAIGN_RUNNING


@pytest.mark.parametrize("start", ["CREATED", "RUNNING", "HALTED"])
def test_campaign_cancel_publishes_campaign_cancelled_after_the_write(deps, start):
    deps.campaigns.seed(campaign_row(start))
    seen = _clock(deps)
    published_after = []
    deps.control.publish = lambda rec: (published_after.append(len(deps.campaigns.writes)),
                                        deps.control.records.append(rec))
    t.cancel_campaign(deps, OPERATOR_A, "camp-1")
    assert published_after == [1]
    (rec,) = deps.control.records
    assert rec["type"] == "CampaignCancelled" and rec["key"] == "camp-1#CANCEL" and rec["campaignId"] == "camp-1"
    # F4b (review G5 cycle 1, D27 W2): issuedAtMs is computed before the write and stored by it, conditional on
    # `authorizations` being unchanged since the read (test_republish.py covers the watermark and the condition).
    assert rec["issuedAtMs"] == deps.campaigns.item(campaignId="camp-1")["cancellation"]["issuedAtMs"]
    assert seen, "the clock was read"


def test_campaign_cancel_refused_write_publishes_nothing(deps):
    deps.campaigns.seed(campaign_row("RUNNING"))
    deps.campaigns.force_condition_failure = True
    with pytest.raises(t.TransitionRefused):
        t.cancel_campaign(deps, OPERATOR_A, "camp-1")
    assert deps.control.records == []
    assert deps.campaigns.item(campaignId="camp-1")["status"] == t.CAMPAIGN_RUNNING
