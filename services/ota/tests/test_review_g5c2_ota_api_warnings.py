# SPDX-License-Identifier: Apache-2.0
"""Review G5 cycle 2, ota-api Warnings 1-4 and flink-sync W2 (cohort side).

* W1: cohort input refusals (COHORT_REGION_UNSUPPORTED, INVALID_COHORT, INVALID_WAVES, INVALID_VIN) are HTTP 400.
* W2: every wave is signed only over the assignment whose root the start approval covers (``waveRoots[n]``).
* W3: the late-joiner job re-signs wave N after a run whose store failed, even with no new VIN.
* W4: a ``WaveReady`` acknowledged during a halt is acted on at resume (and a retried resume).
* flink-sync W2: a VIN that is not a single MQTT topic level (``/``, ``+``, ``#``) is refused at the cohort.
"""
from __future__ import annotations

import json

import pytest

from services.ota import api, cohort, merkle, ota_pb2
from services.ota import signing as s
from services.ota import transitions as t
from services.ota.tests.fakes import signed_messages
from services.ota.tests.fakes import (
    OPERATOR_A,
    OPERATOR_B,
    FakeScanTable,
    VehicleSeed,
    api_event,
    campaign_row,
    kafka_control_event,
    wave_ready,
)

W1 = ["MER00000000000101", "MER00000000000102"]
W2 = ["MER00000000000201", "MER00000000000202", "MER00000000000203"]
NEW_VIN = "MER00000000000401"
JOB = {"otaJob": "late-joiners"}
START = f"{api.P}/campaigns/{{campaignId}}/start-request"


@pytest.fixture
def wired(deps, monkeypatch):
    monkeypatch.setattr(api, "_deps", deps)
    deps.cohort_source.vins_list = W1 + W2
    return deps


def _row(deps) -> dict:
    return deps.campaigns.items[("camp-1",)]


def _started(deps, **over):
    deps.campaigns.seed(campaign_row("CREATED", **over))
    t.request_start(deps, OPERATOR_A, "camp-1")
    t.approve_start(deps, OPERATOR_B, "camp-1")
    deps.control.records.clear()


def _wave_1_done(deps):
    for v in W1:
        deps.vehicle_status.seed(VehicleSeed(v, 1, "INSTALLED").row())


def _open_wave_2(deps):
    _row(deps).update(wave_ready(2))
    _wave_1_done(deps)
    s.on_wave_ready(deps, {"type": "WaveReady", "campaignId": "camp-1", "wave": 2})
    deps.control.records.clear()


def _root_of(deps, wave: int) -> bytes:
    signed = _row(deps)["authorizations"][str(wave)]["authorizationBytes"]
    return ota_pb2.WaveAuthorization.FromString(signed).vin_merkle_root


def _start_via_api(deps) -> dict:
    out = api.handler(api_event("POST", START, OPERATOR_A, {"campaignId": "camp-1"}), None)
    return {"status": out["statusCode"], **json.loads(out["body"])}


# ── W1: input refusals are 400 ──────────────────────────────────────────────


def test_start_request_naming_region_returns_400_with_nothing_written(wired):
    table = FakeScanTable([[{"vin": v} for v in W1 + W2]])
    wired.cohort_source = cohort.DynamoCohortSource(table)
    c = dict(campaign_row("CREATED")["cohort"], region="eu-central")
    wired.campaigns.seed(campaign_row("CREATED", cohort=c))
    out = _start_via_api(wired)
    assert (out["status"], out["error"]) == (400, "COHORT_REGION_UNSUPPORTED")
    assert table.calls == [] and wired.assignments.waves == {} and wired.assignments.remainders == {}
    assert wired.campaigns.writes == [] and _row(wired)["status"] == t.CAMPAIGN_CREATED


@pytest.mark.parametrize("over, code", [
    ({"cohort": {"currentVersions": {}}}, "INVALID_COHORT"),
    ({"waves": [{"wave": 1, "size": 0, "ratePerSecond": 5}]}, "INVALID_WAVES"),
], ids=["no-model", "zero-size"])
def test_cohort_input_refusals_return_400(wired, over, code):
    wired.campaigns.seed(campaign_row("CREATED", **over))
    out = _start_via_api(wired)
    assert (out["status"], out["error"]) == (400, code)
    assert wired.assignments.waves == {} and wired.campaigns.writes == []


# ── flink-sync W2: one VIN rule ─────────────────────────────────────────────


@pytest.mark.parametrize("vin", ["MRDN#1", "MRDN+1", "MRDN/1"], ids=["hash", "plus", "slash"])
def test_vin_that_is_not_one_topic_level_is_invalid(vin):
    with pytest.raises(merkle.InvalidVin):
        merkle.check_vin(vin)
    with pytest.raises(merkle.InvalidVin):
        merkle.merkle_root(["MER00000000000101", vin])


def test_cohort_with_topic_wildcard_vin_refuses_the_start_nothing_written(wired):
    wired.cohort_source.vins_list = W1 + W2 + ["MRDN#1"]
    wired.campaigns.seed(campaign_row("CREATED"))
    with pytest.raises(cohort.CohortRefused) as e:
        t.request_start(wired, OPERATOR_A, "camp-1")
    assert e.value.code == "INVALID_VIN"
    assert wired.assignments.waves == {} and wired.assignments.remainders == {}
    assert wired.campaigns.writes == [] and signed_messages(wired) == []
    assert _row(wired)["status"] == t.CAMPAIGN_CREATED


def test_cohort_with_topic_wildcard_vin_returns_400(wired):
    wired.cohort_source.vins_list = W1 + W2 + ["MRDN#1"]
    wired.campaigns.seed(campaign_row("CREATED"))
    out = _start_via_api(wired)
    assert (out["status"], out["error"]) == (400, "INVALID_VIN")
    assert wired.assignments.waves == {} and wired.campaigns.writes == []


# ── W2: every wave open compares with the approved root ─────────────────────


def test_wave_2_overwritten_after_start_is_refused_nothing_signed(wired):
    _started(wired)
    wired.assignments.put("camp-1", 2, W2[:2] + [NEW_VIN])
    _row(wired).update(wave_ready(2))
    _wave_1_done(wired)
    signed = len(wired.signer.messages)
    with pytest.raises(s.SigningRefused) as e:
        s.on_wave_ready(wired, {"type": "WaveReady", "campaignId": "camp-1", "wave": 2})
    assert e.value.code == "ASSIGNMENT_MISMATCH"
    assert len(wired.signer.messages) == signed and wired.control.records == []
    assert "2" not in _row(wired)["authorizations"]


def test_wave_2_with_the_approved_assignment_opens(wired):
    _started(wired)
    _open_wave_2(wired)
    assert _root_of(wired, 2) == bytes.fromhex(_row(wired)["startRequest"]["waveRoots"]["2"])


# ── W3: the job repairs a failed store ──────────────────────────────────────


def test_job_after_a_failed_store_signs_the_root_with_the_vin_then_nothing(wired):
    _started(wired, includeLateJoiners=True)
    _open_wave_2(wired)
    wired.cohort_source.vins_list = W1 + W2 + [NEW_VIN]
    wired.campaigns.force_condition_failure = True          # the first run's store fails after the append
    with pytest.raises(RuntimeError, match="camp-1"):
        api.handler(JOB, None)
    assert wired.assignments.vins("camp-1", 2) == W2 + [NEW_VIN]
    assert _root_of(wired, 2) == bytes.fromhex(merkle.merkle_root(W2)), "the failed run stored nothing"
    assert api.handler(JOB, None) == {"reissued": ["camp-1"]}
    assert _root_of(wired, 2) == bytes.fromhex(merkle.merkle_root(W2 + [NEW_VIN]))
    signed = len(wired.signer.messages)
    wired.control.records.clear()
    assert api.handler(JOB, None) == {"reissued": []}
    assert len(wired.signer.messages) == signed and wired.control.records == []


def test_reissue_accepts_an_empty_list_and_signs_nothing_when_current(wired):
    _started(wired, includeLateJoiners=True)
    _open_wave_2(wired)
    signed = len(wired.signer.messages)
    assert s.reissue_for_late_joiners(wired, "camp-1", []) is None
    assert len(wired.signer.messages) == signed


# ── W4: a WaveReady dropped during a halt is acted on at resume ─────────────


def _ready_dropped_during_halt(deps):
    _started(deps)
    _row(deps).update(wave_ready(2))
    t.halt_campaign(deps, OPERATOR_A, "camp-1", 1, "operator check")
    out = api.handler(kafka_control_event("camp-1#2#READY"), None)
    assert out == {"opened": 0, "ignored": 0}, "the READY is acknowledged during the halt"
    assert "2" not in _row(deps)["authorizations"]


def test_wave_ready_acknowledged_during_halt_opens_wave_2_on_resume(wired):
    _ready_dropped_during_halt(wired)
    _wave_1_done(wired)
    t.resume_campaign(wired, OPERATOR_A, "camp-1")
    assert _row(wired)["status"] == t.CAMPAIGN_RUNNING
    assert "2" in _row(wired)["authorizations"], "resume must open the wave whose READY was dropped"
    assert _root_of(wired, 2) == bytes.fromhex(merkle.merkle_root(W2))


def test_wave_ready_opens_on_a_retried_resume_after_the_first_failed(wired):
    _ready_dropped_during_halt(wired)
    # wave 1 has no terminal cars yet: the evidence check refuses wave 2, and the committed resume reports it
    # (review G5 cycle 3 W2: 200 plus nextWave, not a 409)
    out = api.handler(api_event("POST", f"{api.P}/campaigns/{{campaignId}}/resume", OPERATOR_A,
                                {"campaignId": "camp-1"}), None)
    assert out["statusCode"] == 200
    assert json.loads(out["body"])["nextWave"] == {"wave": 2, "refused": "EVIDENCE_MISMATCH"}
    assert _row(wired)["status"] == t.CAMPAIGN_RUNNING and "2" not in _row(wired)["authorizations"]
    _wave_1_done(wired)
    t.resume_campaign(wired, OPERATOR_A, "camp-1")
    assert _root_of(wired, 2) == bytes.fromhex(merkle.merkle_root(W2))


def test_resume_without_wave_ready_opens_nothing_new(wired):
    _started(wired)
    t.halt_campaign(wired, OPERATOR_A, "camp-1", 1, "operator check")
    t.resume_campaign(wired, OPERATOR_A, "camp-1")
    assert set(_row(wired)["authorizations"]) == {"1"}


def test_late_joiner_with_a_topic_wildcard_vin_is_counted_and_the_valid_ones_still_join(deps, monkeypatch, capsys):
    """A registry VIN that is not a single MQTT topic level never joins; the job does not fail on it."""
    from services.ota import control
    row = {"campaignId": "camp-1", "cohort": {"model": "m"}, "waves": [{"wave": 1}],
           "startRequest": {"remainderRoot": "r"}}
    monkeypatch.setattr(control.cohort, "check_remainder", lambda *a, **k: [])
    monkeypatch.setattr(control.signing, "check_approved_assignment", lambda *a, **k: None)   # cycle 3 W1 check
    deps.assignments.vins = lambda cid, n: []
    deps.cohort_source.vins = lambda c: ["MER00000000000401", "MRDN#1", "MRDN/2"]
    assert control.new_late_joiners(deps, row) == ["MER00000000000401"]
    emf = [json.loads(ln) for ln in capsys.readouterr().out.splitlines() if ln.startswith("{")]
    assert any(e.get("LateJoinerRefused") == 1 and e.get("code") == "INVALID_VIN" for e in emf)
