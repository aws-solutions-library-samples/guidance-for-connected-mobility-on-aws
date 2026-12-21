# SPDX-License-Identifier: Apache-2.0
"""Security review G5 cycle 1, ota-api Warnings 1 and 2, and install-rules validation (user answer 4, D8).

* W1: a caller in an OTA group with no federated identity (a native Cognito user) is refused ``NOT_FEDERATED``
  (403) by ``require_group`` on every route, before any read, write or sign.
* W2: an operator-halt ``reason`` is 1..256 printable ASCII bytes (``INVALID_REASON``); campaign content is
  bounded on create and edit (``CONTENT_TOO_LARGE``): 64 KiB serialized, 10,000 cohort VINs, 100 waves.
* Rules: ``rules`` accepts only the install rules the car enforces, typed and in range (``INVALID_RULES``).
"""
from __future__ import annotations

import json

import pytest

from services.ota import api
from services.ota import approvals as ap
from services.ota import transitions as t
from services.ota.tests.fakes import (OPERATOR_A, OPERATOR_B, RELEASE_A, api_event, bundle_row, campaign_body,
                                      campaign_row, objects_of)

NATIVE_OPERATOR = ap.Actor(sub="sub-native-op", groups=frozenset({ap.OTA_CAMPAIGN_OPERATOR}))
NATIVE_RELEASE = ap.Actor(sub="sub-native-rel", groups=frozenset({ap.SW_RELEASE_MANAGER}))
C = f"{api.P}/campaigns/{{campaignId}}"
B = f"{api.P}/bundles/{{bundleId}}/versions/{{version}}"
CID = {"campaignId": "camp-1"}
BID = {"bundleId": "meridian-m1", "version": "5.0.0-rc"}
OPERATOR_HALT = [{"wave": 1, "kind": "OPERATOR", "sub": "sub-op-a", "reason": "x", "decidedAtMs": 1,
                  "holdIssuedAtMs": 2}]


@pytest.fixture
def wired(deps, monkeypatch):
    monkeypatch.setattr(api, "_deps", deps)
    return deps


def _call(method, resource, actor, params=None, body=None):
    resp = api.handler(api_event(method, resource, actor, params, body), None)
    return resp["statusCode"], json.loads(resp["body"])


def _snapshot(deps):
    return (len(deps.catalog.writes), len(deps.bundles.writes), len(deps.campaigns.writes),
            len(deps.vehicle_status.writes), len(deps.signer.messages), len(deps.control.records),
            dict(deps.assignments.waves), dict(deps.assignments.remainders), len(objects_of(deps).puts))


def _assert_nothing_done(deps, before):
    assert _snapshot(deps) == before, "a refused native user caused a write, sign, publish or upload"


# ── W1: native users are refused on every route class ───────────────────────

def _seed_bundle_draft(d):
    d.bundles.seed(bundle_row("DRAFT"))


def _seed_bundle_qa(d):
    d.bundles.seed(bundle_row("QA"))


def _seed_created(d):
    d.campaigns.seed(campaign_row("CREATED"))


def _seed_running(d):
    d.campaigns.seed(campaign_row("RUNNING", startApproval={"sub": NATIVE_OPERATOR.sub, "approvalId": "a"}))


def _seed_halted(d):
    d.campaigns.seed(campaign_row("HALTED", haltHistory=list(OPERATOR_HALT)))


NATIVE_CASES = [
    ("publish_rc", "POST", f"{B}/publish", NATIVE_RELEASE, BID, {"channel": "QA"}, _seed_bundle_draft),
    ("request_promotion", "POST", f"{B}/promotion-request", NATIVE_RELEASE, BID, {}, _seed_bundle_qa),
    ("catalog_register", "POST", f"{api.P}/catalog/packages/{{packageId}}/versions", NATIVE_RELEASE,
     {"packageId": "BMS"}, {"version": "9.9.9", "sha256": "0" * 64}, lambda d: None),
    ("create_campaign", "POST", f"{api.P}/campaigns", NATIVE_OPERATOR, {}, campaign_body(), lambda d: None),
    ("update_campaign", "PATCH", C, NATIVE_OPERATOR, CID, {"watchWindowMs": 1}, _seed_created),
    ("request_start", "POST", f"{C}/start-request", NATIVE_OPERATOR, CID, {}, _seed_created),
    ("start_retry", "POST", f"{C}/start-approval", NATIVE_OPERATOR, CID, {}, _seed_running),
    ("halt", "POST", f"{C}/halt", NATIVE_OPERATOR, CID, {"wave": 1, "reason": "stalls"}, _seed_running),
    ("resume_single_operator", "POST", f"{C}/resume", NATIVE_OPERATOR, CID, {}, _seed_halted),
    ("request_resume", "POST", f"{C}/resume-request", NATIVE_OPERATOR, CID, {}, _seed_halted),
    ("request_extension", "POST", f"{C}/waves/{{wave}}/extension-request", NATIVE_OPERATOR,
     {"campaignId": "camp-1", "wave": "1"}, {"newNotAfterMs": 1}, _seed_running),
    ("cancel", "POST", f"{C}/cancel", NATIVE_OPERATOR, CID, {}, _seed_running),
    ("read_rollout", "GET", f"{C}/rollout", NATIVE_OPERATOR, CID, None, _seed_running),
]


@pytest.mark.parametrize("name,method,resource,actor,params,body,seed", NATIVE_CASES, ids=[c[0] for c in NATIVE_CASES])
def test_native_user_in_group_is_refused_not_federated(wired, name, method, resource, actor, params, body, seed):
    seed(wired)
    before = _snapshot(wired)
    status, out = _call(method, resource, actor, params, body)
    assert (status, out.get("error")) == (403, "NOT_FEDERATED"), f"{name}: {status} {out}"
    _assert_nothing_done(wired, before)


def test_start_retry_direct_call_refuses_native_user_before_signing(deps):
    """``approve_start`` on a RUNNING row goes to ``_retry_start``; a native user recorded as the approver is
    refused there, not re-signed."""
    _seed_running(deps)
    before = _snapshot(deps)
    with pytest.raises(ap.OtaRefused) as e:
        t.approve_start(deps, NATIVE_OPERATOR, "camp-1")
    assert e.value.code == "NOT_FEDERATED"
    _assert_nothing_done(deps, before)


def test_single_operator_resume_direct_call_refuses_native_user(deps):
    _seed_halted(deps)
    before = _snapshot(deps)
    with pytest.raises(ap.OtaRefused) as e:
        t.resume_campaign(deps, NATIVE_OPERATOR, "camp-1")
    assert e.value.code == "NOT_FEDERATED"
    _assert_nothing_done(deps, before)


def test_require_group_refuses_empty_federated_ids_and_accepts_federated():
    with pytest.raises(ap.Forbidden) as e:
        ap.require_group(NATIVE_OPERATOR, {ap.OTA_CAMPAIGN_OPERATOR})
    assert e.value.code == "NOT_FEDERATED"
    # A native user in one OTA group calling the other group's route is refused NOT_FEDERATED first.
    with pytest.raises(ap.Forbidden) as e:
        ap.require_group(NATIVE_RELEASE, {ap.OTA_CAMPAIGN_OPERATOR})
    assert e.value.code == "NOT_FEDERATED"
    ap.require_group(OPERATOR_A, {ap.OTA_CAMPAIGN_OPERATOR})
    ap.require_group(RELEASE_A, {ap.SW_RELEASE_MANAGER})


def test_federated_operator_still_halts(wired):
    """Control: the same halt request from a federated operator succeeds."""
    _seed_running(wired)
    status, _ = _call("POST", f"{C}/halt", OPERATOR_A, CID, {"wave": 1, "reason": "stalls"})
    assert status == 200


# ── W2: halt reason ──────────────────────────────────────────────────────────

def test_halt_reason_of_256_printable_ascii_bytes_is_accepted(deps):
    _seed_running(deps)
    entry = t.halt_campaign(deps, OPERATOR_A, "camp-1", 1, "r" * 256)
    assert entry["reason"] == "r" * 256


@pytest.mark.parametrize("reason", ["", "r" * 257, "x" * 300_000, "stalls\n", "caf\u00e9", "tab\there", "\x7f", None, 7],
                         ids=["empty", "257", "300k", "newline", "non-ascii", "tab", "del", "none", "int"])
def test_bad_halt_reason_is_refused_before_any_write(wired, reason):
    _seed_running(wired)
    before = _snapshot(wired)
    status, out = _call("POST", f"{C}/halt", OPERATOR_A, CID, {"wave": 1, "reason": reason})
    assert (status, out.get("error")) == (400, "INVALID_REASON")
    _assert_nothing_done(wired, before)


# ── W2: campaign content bounds ──────────────────────────────────────────────

def _content_size(body):
    content = {f: body.get(f) for f in ap.CAMPAIGN_CONTENT_FIELDS}
    return len(json.dumps(content, separators=(",", ":")).encode("utf-8"))


def _padded_body(total_bytes):
    """campaign_body() whose serialized content is exactly *total_bytes*, padded inside ``thresholds``."""
    body = campaign_body(thresholds=dict(campaign_body()["thresholds"], note=""))
    body["thresholds"]["note"] = "p" * (total_bytes - _content_size(body))
    assert _content_size(body) == total_bytes
    return body


def test_content_of_exactly_64_kib_is_accepted(wired):
    status, _ = _call("POST", f"{api.P}/campaigns", OPERATOR_A, {}, _padded_body(t.MAX_CAMPAIGN_CONTENT_BYTES))
    assert status == 201


def test_content_over_64_kib_is_refused_on_create(wired):
    before = _snapshot(wired)
    status, out = _call("POST", f"{api.P}/campaigns", OPERATOR_A, {}, _padded_body(t.MAX_CAMPAIGN_CONTENT_BYTES + 1))
    assert (status, out.get("error")) == (400, "CONTENT_TOO_LARGE")
    _assert_nothing_done(wired, before)


def test_content_over_64_kib_is_refused_on_edit(wired):
    _seed_created(wired)
    big = _padded_body(t.MAX_CAMPAIGN_CONTENT_BYTES + 1)["thresholds"]
    before = _snapshot(wired)
    status, out = _call("PATCH", C, OPERATOR_A, CID, {"thresholds": big})
    assert (status, out.get("error")) == (400, "CONTENT_TOO_LARGE")
    _assert_nothing_done(wired, before)


def test_more_than_10000_cohort_vins_is_refused(wired):
    vins = [f"MER{i:014d}" for i in range(t.MAX_COHORT_VINS + 1)]
    cohort = dict(campaign_body()["cohort"], vins=vins)
    before = _snapshot(wired)
    for method, resource, params, body in (("POST", f"{api.P}/campaigns", {}, campaign_body(cohort=cohort)),):
        status, out = _call(method, resource, OPERATOR_A, params, body)
        assert (status, out.get("error")) == (400, "CONTENT_TOO_LARGE")
    with pytest.raises(ap.OtaRefused) as e:
        t.check_campaign_content({"cohort": cohort})
    assert e.value.code == "CONTENT_TOO_LARGE"
    t.check_campaign_content({"cohort": dict(cohort, vins=vins[:-1])})   # exactly 10,000: count allowed
    _assert_nothing_done(wired, before)


def test_waves_count_is_capped_at_100(wired):
    waves = [{"wave": n, "size": 1, "ratePerSecond": 5} for n in range(1, t.MAX_WAVES + 2)]
    before = _snapshot(wired)
    status, out = _call("POST", f"{api.P}/campaigns", OPERATOR_A, {}, campaign_body(waves=waves))
    assert (status, out.get("error")) == (400, "CONTENT_TOO_LARGE")
    _seed_created(wired)
    before = _snapshot(wired)
    status, out = _call("PATCH", C, OPERATOR_A, CID, {"waves": waves})
    assert (status, out.get("error")) == (400, "CONTENT_TOO_LARGE")
    _assert_nothing_done(wired, before)
    status, _ = _call("PATCH", C, OPERATOR_A, CID, {"waves": waves[:-1]})
    assert status == 200


# ── Install rules ────────────────────────────────────────────────────────────

FULL_RULES = {"requireParked": True, "maxSpeedKph": 250, "requireIgnitionOff": False, "minSocPct": 100,
              "installWindow": {"startMinute": 0, "endMinute": 1439}, "signalFreshnessMs": 3_600_000}


@pytest.mark.parametrize("rules", [{}, FULL_RULES, {"minSocPct": 0, "maxSpeedKph": 0, "signalFreshnessMs": 1000},
                                   {"installWindow": {"startMinute": 1380, "endMinute": 240}}],
                         ids=["empty", "full-upper", "lower-bounds", "window-over-midnight"])
def test_valid_rules_are_accepted_on_create(wired, rules):
    status, out = _call("POST", f"{api.P}/campaigns", OPERATOR_A, {}, campaign_body(rules=rules))
    assert status == 201, out
    assert wired.campaigns.item(campaignId="camp-1")["rules"] == rules


BAD_RULES = [
    ("unknown-key", {"parked": True}),
    ("unknown-beside-valid", {"minSocPct": 40, "maxTempC": 50}),
    ("not-a-map", ["requireParked"]),
    ("true-as-minSocPct", {"minSocPct": True}),
    ("minSocPct-101", {"minSocPct": 101}),
    ("minSocPct-negative", {"minSocPct": -1}),
    ("minSocPct-float", {"minSocPct": 40.5}),
    ("minSocPct-string", {"minSocPct": "40"}),
    ("maxSpeedKph-251", {"maxSpeedKph": 251}),
    ("signalFreshnessMs-999", {"signalFreshnessMs": 999}),
    ("signalFreshnessMs-over", {"signalFreshnessMs": 3_600_001}),
    ("requireParked-int", {"requireParked": 1}),
    ("requireIgnitionOff-string", {"requireIgnitionOff": "true"}),
    ("window-start-equals-end", {"installWindow": {"startMinute": 60, "endMinute": 60}}),
    ("window-1440", {"installWindow": {"startMinute": 0, "endMinute": 1440}}),
    ("window-extra-key", {"installWindow": {"startMinute": 0, "endMinute": 60, "tz": "UTC"}}),
    ("window-missing-key", {"installWindow": {"startMinute": 0}}),
    ("window-bool", {"installWindow": {"startMinute": False, "endMinute": 60}}),
    ("window-not-map", {"installWindow": [0, 60]}),
]


@pytest.mark.parametrize("rules", [r for _, r in BAD_RULES], ids=[n for n, _ in BAD_RULES])
def test_bad_rules_are_refused_on_create_before_any_write(wired, rules):
    before = _snapshot(wired)
    status, out = _call("POST", f"{api.P}/campaigns", OPERATOR_A, {}, campaign_body(rules=rules))
    assert (status, out.get("error")) == (400, "INVALID_RULES")
    _assert_nothing_done(wired, before)


@pytest.mark.parametrize("rules", [r for _, r in BAD_RULES], ids=[n for n, _ in BAD_RULES])
def test_bad_rules_are_refused_on_edit_before_any_write(wired, rules):
    _seed_created(wired)
    before = _snapshot(wired)
    status, out = _call("PATCH", C, OPERATOR_B, CID, {"rules": rules})
    assert (status, out.get("error")) == (400, "INVALID_RULES")
    _assert_nothing_done(wired, before)


def test_valid_rules_edit_is_written(wired):
    _seed_created(wired)
    status, _ = _call("PATCH", C, OPERATOR_A, CID, {"rules": FULL_RULES})
    assert status == 200
    assert wired.campaigns.item(campaignId="camp-1")["rules"] == FULL_RULES
