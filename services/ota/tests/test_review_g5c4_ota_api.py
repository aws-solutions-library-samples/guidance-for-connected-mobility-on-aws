# SPDX-License-Identifier: Apache-2.0
"""Review G5 cycle 4, ota-api Warnings 1 and 2 and Suggestion 1.

* W1: extension and resume of wave N check its tail (VINs past ``count_N``) against the registry minus the
  start-time remainder (``signing.resolved_minus_remainder``, the read the late-joiner job uses), before any sign.
* W2: ``transitions._resume`` checks each resumed wave before its write, so a mismatch refuses 409 with the row
  still HALTED, the halt open and no resume approval recorded.
* Suggestion 1: the wave N tail holds no VIN of an earlier wave and no duplicate (of the prefix or within the tail).
"""
from __future__ import annotations

import json

import pytest

from services.ota import api, merkle, ota_pb2
from services.ota import signing as s
from services.ota import transitions as t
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
    deps.campaigns.seed(campaign_row("CREATED", includeLateJoiners=True))
    t.request_start(deps, OPERATOR_A, "camp-1")
    t.approve_start(deps, OPERATOR_B, "camp-1")
    _row(deps).update(wave_ready(2))
    for v in W1:
        deps.vehicle_status.seed(VehicleSeed(v, 1, "INSTALLED").row())
    s.on_wave_ready(deps, {"type": "WaveReady", "campaignId": "camp-1", "wave": 2})
    deps.control.records.clear()
    return deps


def _row(deps) -> dict:
    return deps.campaigns.items[("camp-1",)]


def _root_of(deps, wave: int) -> bytes:
    signed = _row(deps)["authorizations"][str(wave)]["authorizationBytes"]
    return ota_pb2.WaveAuthorization.FromString(signed).vin_merkle_root


def _resume_via_api(deps) -> tuple[int, dict]:
    out = api.handler(api_event("POST", RESUME, OPERATOR_A, {"campaignId": "camp-1"}), None)
    return out["statusCode"], json.loads(out["body"])


def _request_extension(deps):
    first = _row(deps)["authorizations"]["2"]["firstNotBeforeMs"]
    s.request_extension(deps, OPERATOR_A, "camp-1", 2, first + 10 * DAY_MS)


# ── W1 + W2: a wave N tail VIN that is not a late joiner ────────────────────


def test_resume_of_wave_n_with_a_tail_vin_outside_the_registry_refuses_before_the_write(wired):
    t.halt_campaign(wired, OPERATOR_A, "camp-1", 2, "operator check")
    wired.assignments.put("camp-1", 2, W2 + [EVIL])
    signed, before = len(wired.authorization_signer.messages), _root_of(wired, 2)
    approvals = len(_row(wired).get("resumeApprovals") or [])
    status, body = _resume_via_api(wired)
    assert (status, body.get("error")) == (409, "ASSIGNMENT_MISMATCH")
    assert len(wired.authorization_signer.messages) == signed and _root_of(wired, 2) == before
    row = _row(wired)
    assert row["status"] == t.CAMPAIGN_HALTED
    assert any(h.get("clearedAtMs") is None for h in row["haltHistory"]), "the halt is still open"
    assert len(row.get("resumeApprovals") or []) == approvals


def test_sign_on_resume_alone_refuses_a_wave_n_tail_vin_outside_the_registry(wired):
    """The last guard: a resume approval row exists (the pre-write check was passed or skipped)."""
    t.halt_campaign(wired, OPERATOR_A, "camp-1", 2, "operator check")
    row = _row(wired)
    row["haltHistory"] = [dict(h, clearedAtMs=1) for h in row["haltHistory"]]
    row["status"] = s.RUNNING
    row["resumeApprovals"] = [{"approvalId": "appr-resume-x", "waves": [2]}]
    wired.assignments.put("camp-1", 2, W2 + [EVIL])
    signed = len(wired.authorization_signer.messages)
    with pytest.raises(s.SigningRefused) as e:
        s.sign_on_resume(wired, "camp-1", 2, "appr-resume-x")
    assert e.value.code == "ASSIGNMENT_MISMATCH" and len(wired.authorization_signer.messages) == signed


def test_extension_of_wave_n_with_a_tail_vin_outside_the_registry_is_refused(wired):
    _request_extension(wired)
    wired.assignments.put("camp-1", 2, W2 + [EVIL])
    signed = len(wired.authorization_signer.messages)
    with pytest.raises(s.SigningRefused) as e:
        s.approve_extension(wired, OPERATOR_B, "camp-1", 2)
    assert e.value.code == "ASSIGNMENT_MISMATCH"
    assert len(wired.authorization_signer.messages) == signed and "extensionApprovals" not in _row(wired)


# ── Suggestion 1: earlier-wave VINs and duplicates in the tail ──────────────


@pytest.mark.parametrize("tail", [[W1[0]], [W2[0]], [NEW_VIN, NEW_VIN]],
                         ids=["vin-of-wave-1", "duplicate-of-prefix", "duplicate-within-tail"])
def test_job_refuses_a_wave_n_tail_that_is_not_new_late_joiners(wired, tail):
    wired.cohort_source.vins_list = W1 + W2 + [NEW_VIN]
    wired.assignments.put("camp-1", 2, W2 + tail)
    signed, before = len(wired.authorization_signer.messages), _root_of(wired, 2)
    assert api.handler(JOB, None) == {"reissued": [], "refused": ["camp-1"]}
    assert len(wired.authorization_signer.messages) == signed and _root_of(wired, 2) == before


def test_extension_refuses_a_wave_n_tail_holding_a_vin_of_wave_1(wired):
    _request_extension(wired)
    wired.assignments.put("camp-1", 2, W2 + [W1[0]])
    signed = len(wired.authorization_signer.messages)
    with pytest.raises(s.SigningRefused) as e:
        s.approve_extension(wired, OPERATOR_B, "camp-1", 2)
    assert e.value.code == "ASSIGNMENT_MISMATCH" and len(wired.authorization_signer.messages) == signed


# ── a real late joiner still signs ──────────────────────────────────────────


def test_resume_of_wave_n_with_a_late_joiner_appended_while_halted_signs(wired):
    t.halt_campaign(wired, OPERATOR_A, "camp-1", 2, "operator check")
    wired.cohort_source.vins_list = W1 + W2 + [NEW_VIN]
    assert s.reissue_for_late_joiners(wired, "camp-1", [NEW_VIN]) is None    # appended; signing waits for resume
    assert wired.assignments.vins("camp-1", 2) == W2 + [NEW_VIN]
    status, _ = _resume_via_api(wired)
    assert status == 200
    assert _row(wired)["status"] == t.CAMPAIGN_RUNNING
    assert _root_of(wired, 2) == bytes.fromhex(merkle.merkle_root(W2 + [NEW_VIN]))


def test_extension_of_wave_n_with_a_late_joiner_signs(wired):
    wired.cohort_source.vins_list = W1 + W2 + [NEW_VIN]
    assert api.handler(JOB, None) == {"reissued": ["camp-1"]}
    _request_extension(wired)
    signed = len(wired.authorization_signer.messages)
    s.approve_extension(wired, OPERATOR_B, "camp-1", 2)
    assert len(wired.authorization_signer.messages) == signed + 1
    assert _root_of(wired, 2) == bytes.fromhex(merkle.merkle_root(W2 + [NEW_VIN]))
