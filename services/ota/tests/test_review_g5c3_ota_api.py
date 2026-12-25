# SPDX-License-Identifier: Apache-2.0
"""Review G5 cycle 3, ota-api Warnings 1 and 2.

* W1: ``startRequest.waveCounts`` (per-wave VIN count) is inside the start hash, and every sign path (wave open,
  late-joiner re-sign, extension, resume) checks the current assignment against the approved roots and counts
  (``signing.check_approved_assignment``) before any sign or write; the late-joiner job checks before it computes
  late joiners, so a tampered object can't make approved VINs look new.
* W2: a committed resume whose next wave can't open returns 200 with ``nextWave: {"wave": n, "refused": code}``
  (logged, EMF ``ControlRefused``); a retry returns the same; non-refusal errors still raise.
"""
from __future__ import annotations

import json
from decimal import Decimal

import pytest

from services.ota import api, merkle, ota_pb2
from services.ota import approvals as ap
from services.ota import signing as s
from services.ota import transitions as t
from services.ota.approvals import OtaRefused
from services.ota.tests.fakes import signed_messages
from services.ota.tests.fakes import OPERATOR_A, OPERATOR_B, VehicleSeed, api_event, campaign_row, wave_ready

W1 = ["MER00000000000101", "MER00000000000102"]
W2 = ["MER00000000000201", "MER00000000000202", "MER00000000000203"]
NEW_VIN = "MER00000000000401"
EVIL = "EVIL0000000000001"
JOB = {"otaJob": "late-joiners"}
RESUME = f"{api.P}/campaigns/{{campaignId}}/resume"
DAY_MS = 24 * 3600 * 1000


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


def _emf(capsys) -> list[dict]:
    return [json.loads(ln) for ln in capsys.readouterr().out.splitlines() if ln.startswith("{")]


def _resume_via_api(deps) -> tuple[int, dict]:
    out = api.handler(api_event("POST", RESUME, OPERATOR_A, {"campaignId": "camp-1"}), None)
    return out["statusCode"], json.loads(out["body"])


# ── W1: waveCounts in the start hash ────────────────────────────────────────


def test_start_request_stores_wave_counts_inside_the_hash(wired):
    wired.campaigns.seed(campaign_row("CREATED"))
    req = t.request_start(wired, OPERATOR_A, "camp-1")
    assert req["waveCounts"] == {"1": 2, "2": 3}
    row = _row(wired)
    assert req["contentHash"] == ap.campaign_start_hash(row, req["waveRoots"], req["remainderRoot"],
                                                        {"1": 2, "2": 3})
    assert req["contentHash"] != ap.campaign_start_hash(row, req["waveRoots"], req["remainderRoot"],
                                                        {"1": 3, "2": 2}), "waveCounts must be inside the hash"
    assert req["contentHash"] == ap.campaign_start_hash(row, req["waveRoots"], req["remainderRoot"],
                                                        {"1": Decimal(2), "2": Decimal(3)}), "DynamoDB numbers"


def test_approve_refuses_a_start_request_whose_counts_were_rewritten(wired):
    wired.campaigns.seed(campaign_row("CREATED"))
    t.request_start(wired, OPERATOR_A, "camp-1")
    _row(wired)["startRequest"]["waveCounts"] = {"1": 1, "2": 4}
    with pytest.raises(OtaRefused):
        t.approve_start(wired, OPERATOR_B, "camp-1")
    assert signed_messages(wired) == [] and _row(wired)["status"] == "START_REQUESTED"


def test_row_started_without_wave_counts_opens_nothing(wired):
    _started(wired)
    del _row(wired)["startRequest"]["waveCounts"]
    _row(wired).update(wave_ready(2))
    _wave_1_done(wired)
    signed = len(wired.authorization_signer.messages)
    with pytest.raises(s.SigningRefused) as e:
        s.on_wave_ready(wired, {"type": "WaveReady", "campaignId": "camp-1", "wave": 2})
    assert e.value.code == "ASSIGNMENT_MISMATCH"
    assert len(wired.authorization_signer.messages) == signed and "2" not in _row(wired)["authorizations"]


# ── W1 (a): the late-joiner job over a tampered wave N ──────────────────────


def test_job_over_an_overwritten_wave_n_signs_nothing_and_refuses(wired, capsys):
    _started(wired, includeLateJoiners=True)
    _open_wave_2(wired)
    wired.assignments.put("camp-1", 2, [EVIL])
    signed, before = len(wired.authorization_signer.messages), _root_of(wired, 2)
    capsys.readouterr()
    assert api.handler(JOB, None) == {"reissued": [], "refused": ["camp-1"]}
    assert wired.assignments.vins("camp-1", 2) == [EVIL], "nothing appended (added 0)"
    assert len(wired.authorization_signer.messages) == signed and wired.control.records == []
    assert _root_of(wired, 2) == before
    lines = _emf(capsys)
    assert any(e.get("LateJoinerRefused") == 1 and e.get("code") == "ASSIGNMENT_MISMATCH" for e in lines)
    assert not any(e.get("event") == "ota_late_joiners" for e in lines)


def test_job_refuses_a_wave_n_tail_vin_that_is_not_a_late_joiner(wired):
    """The approved prefix is intact but a VIN outside the registry was added past count_N."""
    _started(wired, includeLateJoiners=True)
    _open_wave_2(wired)
    wired.assignments.put("camp-1", 2, W2 + [EVIL])
    signed = len(wired.authorization_signer.messages)
    assert api.handler(JOB, None) == {"reissued": [], "refused": ["camp-1"]}
    assert len(wired.authorization_signer.messages) == signed
    assert _root_of(wired, 2) == bytes.fromhex(merkle.merkle_root(W2))


def test_job_refuses_an_earlier_wave_with_vins_past_its_count(wired):
    _started(wired, includeLateJoiners=True)
    _open_wave_2(wired)
    wired.cohort_source.vins_list = W1 + W2 + [NEW_VIN]
    wired.assignments.put("camp-1", 1, W1 + [NEW_VIN])     # prefix intact, one VIN too many in wave 1
    signed = len(wired.authorization_signer.messages)
    assert api.handler(JOB, None) == {"reissued": [], "refused": ["camp-1"]}
    assert len(wired.authorization_signer.messages) == signed
    assert wired.assignments.vins("camp-1", 2) == W2


def test_reissue_over_an_overwritten_wave_n_appends_and_signs_nothing(wired):
    _started(wired, includeLateJoiners=True)
    _open_wave_2(wired)
    wired.assignments.put("camp-1", 2, [EVIL])
    signed = len(wired.authorization_signer.messages)
    with pytest.raises(s.SigningRefused) as e:
        s.reissue_for_late_joiners(wired, "camp-1", [NEW_VIN])
    assert e.value.code == "ASSIGNMENT_MISMATCH"
    assert wired.assignments.vins("camp-1", 2) == [EVIL] and len(wired.authorization_signer.messages) == signed


def test_legitimate_late_joiner_append_still_signs(wired):
    _started(wired, includeLateJoiners=True)
    _open_wave_2(wired)
    wired.cohort_source.vins_list = W1 + W2 + [NEW_VIN]
    assert api.handler(JOB, None) == {"reissued": ["camp-1"]}
    assert wired.assignments.vins("camp-1", 2) == W2 + [NEW_VIN], "the approved prefix is preserved"
    assert _root_of(wired, 2) == bytes.fromhex(merkle.merkle_root(W2 + [NEW_VIN]))
    assert api.handler(JOB, None) == {"reissued": []}, "the next run finds wave N current"


# ── W1 (b): resume and extension over a tampered wave ───────────────────────


def test_resume_over_an_overwritten_wave_1_signs_nothing_for_it(wired):
    _started(wired)
    t.halt_campaign(wired, OPERATOR_A, "camp-1", 1, "operator check")
    wired.assignments.put("camp-1", 1, [EVIL, W1[1]])
    before, signed = _root_of(wired, 1), len(wired.authorization_signer.messages)
    approvals_before = len(_row(wired).get("resumeApprovals") or [])
    status, body = _resume_via_api(wired)
    assert (status, body.get("error")) == (409, "ASSIGNMENT_MISMATCH")
    assert len(wired.authorization_signer.messages) == signed and _root_of(wired, 1) == before
    assert _row(wired)["status"] == t.CAMPAIGN_HALTED, "cycle 4 W2: refused before the resume write"
    assert any(h.get("clearedAtMs") is None for h in _row(wired)["haltHistory"]), "the halt is still open"
    assert len(_row(wired).get("resumeApprovals") or []) == approvals_before, "no resume approval recorded"


def test_resume_over_wave_1_with_an_extra_vin_signs_nothing(wired):
    _started(wired)
    t.halt_campaign(wired, OPERATOR_A, "camp-1", 1, "operator check")
    wired.assignments.put("camp-1", 1, W1 + [EVIL])         # prefix intact; wave 1 is not wave N
    signed = len(wired.authorization_signer.messages)
    with pytest.raises(s.SigningRefused) as e:
        t.resume_campaign(wired, OPERATOR_A, "camp-1")
    assert e.value.code == "ASSIGNMENT_MISMATCH" and len(wired.authorization_signer.messages) == signed


def test_extension_over_an_overwritten_wave_is_refused(wired):
    _started(wired)
    first = _row(wired)["authorizations"]["1"]["firstNotBeforeMs"]
    s.request_extension(wired, OPERATOR_A, "camp-1", 1, first + 10 * DAY_MS)
    wired.assignments.put("camp-1", 1, [EVIL, W1[1]])
    signed = len(wired.authorization_signer.messages)
    with pytest.raises(s.SigningRefused) as e:
        s.approve_extension(wired, OPERATOR_B, "camp-1", 1)
    assert e.value.code == "ASSIGNMENT_MISMATCH"
    assert len(wired.authorization_signer.messages) == signed and "extensionApprovals" not in _row(wired)


def test_extension_over_the_approved_assignment_signs(wired):
    _started(wired)
    first = _row(wired)["authorizations"]["1"]["firstNotBeforeMs"]
    s.request_extension(wired, OPERATOR_A, "camp-1", 1, first + 10 * DAY_MS)
    s.approve_extension(wired, OPERATOR_B, "camp-1", 1)
    assert _root_of(wired, 1) == bytes.fromhex(merkle.merkle_root(W1))


# ── W2: a committed resume reports the next wave's refusal ──────────────────


def _ready_dropped_during_halt(deps):
    _started(deps)
    _row(deps).update(wave_ready(2))
    t.halt_campaign(deps, OPERATOR_A, "camp-1", 1, "operator check")
    _wave_1_done(deps)


def test_resume_with_next_wave_assignment_mismatch_returns_200_and_the_retry_the_same(wired, capsys):
    _ready_dropped_during_halt(wired)
    wired.assignments.put("camp-1", 2, W2[:2] + [EVIL])
    capsys.readouterr()
    status, body = _resume_via_api(wired)
    assert status == 200
    assert body.get("nextWave") == {"wave": 2, "refused": "ASSIGNMENT_MISMATCH"}
    assert _row(wired)["status"] == t.CAMPAIGN_RUNNING and "2" not in _row(wired)["authorizations"]
    assert "nextWave" not in _row(wired)["resumeApprovals"][-1], "the stored approval is not changed"
    assert any(e.get("ControlRefused") == 1 and e.get("code") == "ASSIGNMENT_MISMATCH" and e.get("wave") == 2
               for e in _emf(capsys))
    signed = len(wired.authorization_signer.messages)
    retry_status, retry = _resume_via_api(wired)
    assert (retry_status, retry) == (200, body)
    assert len(wired.authorization_signer.messages) == signed


def test_resume_with_next_wave_signer_failure_still_raises(wired):
    _ready_dropped_during_halt(wired)
    real = wired.authorization_signer.sign

    def sign(message: bytes) -> bytes:
        if ota_pb2.WaveAuthorization.FromString(message).wave == 2:
            raise RuntimeError("KMS unavailable")
        return real(message)
    wired.authorization_signer.sign = sign
    with pytest.raises(RuntimeError, match="KMS"):
        t.resume_campaign(wired, OPERATOR_A, "camp-1")
    assert _row(wired)["status"] == t.CAMPAIGN_RUNNING and "2" not in _row(wired)["authorizations"]
