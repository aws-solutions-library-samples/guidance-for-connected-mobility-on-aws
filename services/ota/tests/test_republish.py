# SPDX-License-Identifier: Apache-2.0
"""Review G5 cycle 1, ota-api Warnings 1-2: a committed halt, cancel, start, wave open or resume whose publish or
sign failed is repaired by a retry (D27 W2, D29, D30), and the ``ota-control`` consumer acknowledges refusals no
retry can change.
"""
from __future__ import annotations

import json

import pytest
from botocore.exceptions import ClientError

from services.ota import api, control, merkle
from services.ota import ota_pb2
from services.ota import signing as s
from services.ota import transitions as t
from services.ota.tests.fakes import signed_messages
from services.ota.tests.fakes import NOW_MS, OPERATOR_A, OPERATOR_B, campaign_row, kafka_control_event
from services.ota.tests.test_signing import (AUTH_W1, AUTH_W1_MSG, START_APPROVAL, W1_VINS, W2_VINS, _assert_signed,
                                             _opened, _running)


class _FailOnce:
    """Wraps a callable; the first call raises *exc*, later calls go through."""

    def __init__(self, fn, exc):
        self.fn, self.exc, self.calls = fn, exc, 0

    def __call__(self, *a, **k):
        self.calls += 1
        if self.calls == 1:
            raise self.exc
        return self.fn(*a, **k)


def _kms_error():
    return ClientError({"Error": {"Code": "KMSInternalException", "Message": "boom"}}, "Sign")


def _auth(wave: int, issued_at_ms: int) -> dict:
    msg = ota_pb2.WaveAuthorization()
    msg.CopyFrom(AUTH_W1_MSG)
    msg.wave, msg.issued_at_ms = wave, issued_at_ms
    vins = W1_VINS if wave == 1 else W2_VINS
    msg.vin_merkle_root = bytes.fromhex(merkle.merkle_root(vins))     # review G5 cycle 5 W1: m covers the root
    return {"wave": wave, "authorizationBytes": msg.SerializeToString(), "signatureDer": b"sig-w%d" % wave,
            "firstNotBeforeMs": AUTH_W1["firstNotBeforeMs"], "signedVinCount": len(vins)}


def _row(deps):
    return deps.campaigns.item(campaignId="camp-1")


# ── 1. cancel watermark ──────────────────────────────────────────────────────


def test_cancel_issued_at_is_after_every_stored_authorization_and_stored(deps):
    ahead = NOW_MS + 60_000                    # a signer whose clock ran ahead of this Lambda's
    deps.campaigns.seed(campaign_row("RUNNING", authorizations={"1": _auth(1, NOW_MS - 5), "2": _auth(2, ahead)}))
    cancel = t.cancel_campaign(deps, OPERATOR_A, "camp-1")
    (rec,) = deps.control.records
    assert rec["issuedAtMs"] == ahead + 1, "CANCEL must be strictly newer than the newest authorization"
    assert _row(deps)["cancellation"]["issuedAtMs"] == rec["issuedAtMs"] == cancel["issuedAtMs"]
    assert len(deps.campaigns.writes) == 1


def test_cancel_issued_at_is_now_when_the_clock_is_ahead(deps):
    deps.campaigns.seed(campaign_row("RUNNING", authorizations={"1": _auth(1, NOW_MS - 5)}))
    t.cancel_campaign(deps, OPERATOR_A, "camp-1")
    assert deps.control.records[0]["issuedAtMs"] == NOW_MS


def test_cancel_refused_when_an_authorization_is_stored_after_the_read(deps):
    deps.campaigns.seed(campaign_row("RUNNING", authorizations={"1": _auth(1, NOW_MS - 5)}))
    deps.campaigns.before_write = lambda tbl: tbl.seed(campaign_row(
        "RUNNING", authorizations={"1": _auth(1, NOW_MS + 90_000)}))
    with pytest.raises(t.TransitionRefused):
        t.cancel_campaign(deps, OPERATOR_A, "camp-1")
    assert deps.control.records == []
    assert _row(deps)["status"] == "RUNNING"


# ── 2. idempotent halt and cancel ────────────────────────────────────────────


def test_halt_retry_after_publish_failure_delivers_the_identical_record(deps):
    deps.campaigns.seed(campaign_row("RUNNING", authorizations={"1": _auth(1, NOW_MS + 60_000)}))
    real = deps.control.publish
    deps.control.publish = _FailOnce(real, RuntimeError("MSK down"))
    with pytest.raises(RuntimeError):
        t.halt_campaign(deps, OPERATOR_A, "camp-1", 1, "stalls")
    assert _row(deps)["status"] == "HALTED" and deps.control.records == []
    entry = t.halt_campaign(deps, OPERATOR_A, "camp-1", 1, "stalls again")
    (rec,) = deps.control.records
    stored = _row(deps)["haltHistory"][-1]
    assert rec == {"type": "WaveHalted", "key": "camp-1#1#HALT", "campaignId": "camp-1", "wave": 1,
                   "decidedAtMs": stored["decidedAtMs"], "holdIssuedAtMs": stored["holdIssuedAtMs"]}
    assert entry == stored and len(_row(deps)["haltHistory"]) == 1
    assert len(deps.campaigns.writes) == 1, "a retry never writes a second time"


def test_halt_of_a_halted_campaign_without_an_open_halt_on_that_wave_is_refused(deps):
    deps.campaigns.seed(campaign_row("HALTED", haltHistory=[{"wave": 2, "kind": "OPERATOR", "decidedAtMs": 1,
                                                             "holdIssuedAtMs": 2}]))
    with pytest.raises(t.TransitionRefused):
        t.halt_campaign(deps, OPERATOR_A, "camp-1", 1, "x")
    assert deps.control.records == [] and deps.campaigns.writes == []


def test_cancel_retry_after_publish_failure_delivers_the_identical_record(deps):
    deps.campaigns.seed(campaign_row("RUNNING", authorizations={"1": _auth(1, NOW_MS + 60_000)}))
    real = deps.control.publish
    deps.control.publish = _FailOnce(real, RuntimeError("MSK down"))
    with pytest.raises(RuntimeError):
        t.cancel_campaign(deps, OPERATOR_A, "camp-1")
    assert _row(deps)["status"] == "CANCELLED" and deps.control.records == []
    deps.now_ms = lambda: NOW_MS + 999_999              # a later retry still sends the stored watermark
    out = t.cancel_campaign(deps, OPERATOR_A, "camp-1")
    (rec,) = deps.control.records
    assert rec == {"type": "CampaignCancelled", "key": "camp-1#CANCEL", "campaignId": "camp-1",
                   "issuedAtMs": NOW_MS + 60_001}
    assert out == _row(deps)["cancellation"]
    assert len(deps.campaigns.writes) == 1, "a retry never writes a second time"


def test_halt_and_cancel_retries_return_200_through_the_api(deps, monkeypatch):
    from services.ota.tests.fakes import api_event
    monkeypatch.setattr(api, "_deps", deps)
    deps.campaigns.seed(campaign_row("RUNNING"))
    path = {"campaignId": "camp-1"}
    for _ in range(2):
        r = api.handler(api_event("POST", "/api/v1/ota/campaigns/{campaignId}/halt", OPERATOR_A, path,
                                  {"wave": 1, "reason": "x"}), None)
        assert r["statusCode"] == 200, r
    for _ in range(2):
        r = api.handler(api_event("POST", "/api/v1/ota/campaigns/{campaignId}/cancel", OPERATOR_A, path, {}), None)
        assert r["statusCode"] == 200, r
    assert [x["type"] for x in deps.control.records] == ["WaveHalted"] * 2 + ["CampaignCancelled"] * 2


# ── 3. ensure and republish ──────────────────────────────────────────────────


def _start(deps):
    deps.campaigns.seed(campaign_row("CREATED"))
    deps.assignments.append("camp-1", 1, list(W1_VINS))
    deps.assignments.append("camp-1", 2, list(W2_VINS))
    t.request_start(deps, OPERATOR_A, "camp-1")


def test_kms_failure_after_running_write_retried_start_signs_wave_1(deps):
    _start(deps)
    deps.authorization_signer.sign = _FailOnce(deps.authorization_signer.sign, _kms_error())
    with pytest.raises(ClientError):
        t.approve_start(deps, OPERATOR_B, "camp-1")
    assert _row(deps)["status"] == "RUNNING" and "authorizations" not in _row(deps)
    approval = t.approve_start(deps, OPERATOR_B, "camp-1")
    row = _row(deps)
    assert approval == row["startApproval"]
    _assert_signed(deps, row["authorizations"]["1"], wave=1, vins=W1_VINS, approval_id=approval["approvalId"])
    assert len(deps.authorization_signer.messages) == 1 and len(_opened(deps)) == 1


def test_retried_start_republishes_a_stored_wave_1_and_signs_nothing(deps):
    _start(deps)
    real = deps.control.publish
    deps.control.publish = _FailOnce(real, RuntimeError("MSK down"))
    with pytest.raises(RuntimeError):
        t.approve_start(deps, OPERATOR_B, "camp-1")
    stored = _row(deps)["authorizations"]["1"]
    t.approve_start(deps, OPERATOR_B, "camp-1")
    assert len(deps.authorization_signer.messages) == 1, "a stored authorization is republished, not re-signed"
    (rec, swa), = _opened(deps)
    assert swa.authorization_bytes == stored["authorizationBytes"] and swa.signature_der == stored["signatureDer"]


def test_retried_start_by_another_person_is_refused(deps):
    _start(deps)
    deps.authorization_signer.sign = _FailOnce(deps.authorization_signer.sign, _kms_error())
    with pytest.raises(ClientError):
        t.approve_start(deps, OPERATOR_B, "camp-1")
    with pytest.raises(t.TransitionRefused):
        t.approve_start(deps, OPERATOR_A, "camp-1")
    assert signed_messages(deps) == [] and deps.control.records == []


def test_repeated_wave_ready_after_publish_failure_republishes_the_same_bytes(deps):
    _running(deps)
    real = deps.control.publish
    deps.control.publish = _FailOnce(real, RuntimeError("MSK down"))
    with pytest.raises(RuntimeError):
        s.on_wave_ready(deps, {"campaignId": "camp-1", "wave": 2})
    stored = _row(deps)["authorizations"]["2"]
    out = s.on_wave_ready(deps, {"campaignId": "camp-1", "wave": 2})
    assert len(deps.authorization_signer.messages) == 1, "republish signs nothing"
    assert out == stored
    (rec, swa), = _opened(deps)
    assert rec["key"] == "camp-1#2#OPEN" and rec["issuedAtMs"] == NOW_MS
    assert swa.authorization_bytes == stored["authorizationBytes"] and swa.signature_der == stored["signatureDer"]


def test_republish_is_refused_on_a_halted_wave(deps):
    _running(deps)
    s.on_wave_ready(deps, {"campaignId": "camp-1", "wave": 2})
    deps.control.records.clear()
    row = _row(deps)
    row["haltHistory"] = [{"wave": 2, "kind": "SYSTEM", "decidedAtMs": NOW_MS, "holdIssuedAtMs": NOW_MS + 1}]
    deps.campaigns.seed(row)
    with pytest.raises(s.SigningRefused) as e:
        s.on_wave_ready(deps, {"campaignId": "camp-1", "wave": 2})
    assert e.value.code == "HALTED" and deps.control.records == []


def _halted_two_waves(deps):
    _running(deps, status="HALTED")
    row = _row(deps)
    row["authorizations"]["2"] = _auth(2, NOW_MS - 100)
    row["haltHistory"] = [{"wave": w, "kind": "OPERATOR", "decidedAtMs": NOW_MS - 50, "holdIssuedAtMs": NOW_MS - 40}
                          for w in (1, 2)]
    deps.campaigns.seed(row)


def test_resume_with_wave_1_failing_still_signs_wave_2_and_raises(deps):
    _halted_two_waves(deps)
    deps.authorization_signer.sign = _FailOnce(deps.authorization_signer.sign, _kms_error())
    with pytest.raises(ClientError):
        t.resume_campaign(deps, OPERATOR_A, "camp-1")
    row = _row(deps)
    assert row["status"] == "RUNNING"
    assert row["authorizations"]["1"] == AUTH_W1, "wave 1 sign failed"
    approval = row["resumeApprovals"][-1]
    _assert_signed(deps, row["authorizations"]["2"], wave=2, vins=W2_VINS, approval_id=approval["approvalId"],
                   window_cap_ms=s.MAX_EXTENDED_WINDOW_MS)


def test_retried_resume_signs_the_failed_wave_and_republishes_the_other(deps):
    _halted_two_waves(deps)
    deps.authorization_signer.sign = _FailOnce(deps.authorization_signer.sign, _kms_error())
    with pytest.raises(ClientError):
        t.resume_campaign(deps, OPERATOR_A, "camp-1")
    w2 = _row(deps)["authorizations"]["2"]
    deps.control.records.clear()
    before = len(deps.authorization_signer.messages)
    approval = t.resume_campaign(deps, OPERATOR_A, "camp-1")
    row = _row(deps)
    assert len(deps.authorization_signer.messages) == before + 1, "only wave 1 is signed on the retry"
    assert ota_pb2.WaveAuthorization.FromString(deps.authorization_signer.messages[-1]).wave == 1
    assert row["authorizations"]["2"] == w2 and len(row["resumeApprovals"]) == 1
    assert approval == row["resumeApprovals"][-1]
    assert sorted(r["wave"] for r, _ in _opened(deps)) == [1, 2]


# ── 4. ota-control consumer: terminal refusals are acknowledged ─────────────


@pytest.fixture
def wired(deps, monkeypatch):
    monkeypatch.setattr(api, "_deps", deps)
    return deps


def test_terminal_refusal_codes():
    assert control.TERMINAL_REFUSAL_CODES == frozenset({"HALTED", "CANCELLED", "NOT_RUNNING", "INVALID_WAVE",
                                                 "ASSIGNMENT_MISMATCH"})


@pytest.mark.parametrize("code", sorted(control.TERMINAL_REFUSAL_CODES))
def test_terminal_refusal_is_acknowledged_with_a_metric(wired, monkeypatch, capsys, code):
    def refuse(d, rec):
        raise s.SigningRefused(code, "terminal")
    monkeypatch.setattr(s, "open_wave", refuse)
    out = api.handler(kafka_control_event("camp-1#2#READY"), None)
    assert out == {"opened": 0, "ignored": 0}
    (line,) = [ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("{")]
    rec = json.loads(line)
    assert rec["_aws"]["CloudWatchMetrics"] == [{"Namespace": "CMS/Ota", "Dimensions": [[]],
                                                 "Metrics": [{"Name": "ControlRefused", "Unit": "Count"}]}]
    assert rec["ControlRefused"] == 1 and rec["code"] == code and rec["campaignId"] == "camp-1" and rec["wave"] == 2


def test_halted_campaign_ready_record_is_acknowledged(wired):
    _running(wired, status="HALTED", haltHistory=[{"wave": 1, "kind": "SYSTEM", "decidedAtMs": 1}])
    assert api.handler(kafka_control_event("camp-1#2#READY"), None) == {"opened": 0, "ignored": 0}
    assert signed_messages(wired) == [] and wired.control.records == []


def test_kms_error_in_wave_open_raises(wired):
    _running(wired)
    wired.authorization_signer.sign = _FailOnce(wired.authorization_signer.sign, _kms_error())
    with pytest.raises(ClientError):
        api.handler(kafka_control_event("camp-1#2#READY"), None)


def test_non_terminal_refusal_still_raises(wired):
    _running(wired)
    wired.campaigns.force_condition_failure = True
    with pytest.raises(s.SigningRefused) as e:
        api.handler(kafka_control_event("camp-1#2#READY"), None)
    assert e.value.code == "STORE_CONDITION_FAILED"
