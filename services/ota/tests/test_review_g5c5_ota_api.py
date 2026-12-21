# SPDX-License-Identifier: Apache-2.0
"""Review G5 cycle 5, ota-api Warnings 1 and 2.

* W1: the registry rule applies only to wave N VINs past ``m``, the stored authorization's ``signedVinCount``
  (the VINs its signed ``vin_merkle_root`` covers, checked when they were signed). A signed late joiner that later
  leaves the registry (deleted, or moved off the cohort's model) no longer blocks resume, extension or the job.
  The prefix ``current[:m]`` must hash to the stored root; a stored authorization without ``signedVinCount``
  refuses.
* W2: without ``includeLateJoiners`` wave N's tail must be empty, and the registry is never read.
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
OTHER_VIN = "MER00000000000402"
EVIL = "EVIL0000000000001"
JOB = {"otaJob": "late-joiners"}
RESUME = f"{api.P}/campaigns/{{campaignId}}/resume"
DAY_MS = 24 * 3600 * 1000


def _open_wave_2(deps, monkeypatch, *, late_joiners: bool):
    monkeypatch.setattr(api, "_deps", deps)
    deps.cohort_source.vins_list = W1 + W2
    deps.campaigns.seed(campaign_row("CREATED", includeLateJoiners=late_joiners))
    t.request_start(deps, OPERATOR_A, "camp-1")
    t.approve_start(deps, OPERATOR_B, "camp-1")
    _row(deps).update(wave_ready(2))
    for v in W1:
        deps.vehicle_status.seed(VehicleSeed(v, 1, "INSTALLED").row())
    s.on_wave_ready(deps, {"type": "WaveReady", "campaignId": "camp-1", "wave": 2})
    deps.control.records.clear()
    return deps


@pytest.fixture
def wired(deps, monkeypatch):
    return _open_wave_2(deps, monkeypatch, late_joiners=True)


@pytest.fixture
def joined(wired):
    """The job appended NEW_VIN to wave 2 and signed it (``signedVinCount`` 4)."""
    wired.cohort_source.vins_list = W1 + W2 + [NEW_VIN]
    assert api.handler(JOB, None) == {"reissued": ["camp-1"]}
    assert _row(wired)["authorizations"]["2"]["signedVinCount"] == len(W2) + 1
    assert _root_of(wired, 2) == bytes.fromhex(merkle.merkle_root(W2 + [NEW_VIN]))
    return wired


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


def _leave_registry(deps, how: str) -> None:
    """NEW_VIN leaves the cohort: its vehicle row is deleted, or its ``modelManifestName`` changes."""
    if how == "deleted":
        deps.cohort_source.vins_list = W1 + W2
        return
    models = {v: "meridian-m1" for v in W1 + W2}
    models[NEW_VIN] = "meridian-other"
    deps.cohort_source.vins = lambda cohort: [v for v, m in models.items() if m == cohort["model"]]


def _assert_resume_refused(deps) -> None:
    signed, before = len(deps.authorization_signer.messages), _root_of(deps, 2)
    approvals = len(_row(deps).get("resumeApprovals") or [])
    status, body = _resume_via_api(deps)
    assert (status, body.get("error")) == (409, "ASSIGNMENT_MISMATCH")
    assert len(deps.authorization_signer.messages) == signed and _root_of(deps, 2) == before
    row = _row(deps)
    assert row["status"] == t.CAMPAIGN_HALTED
    assert any(h.get("clearedAtMs") is None for h in row["haltHistory"]), "the halt is still open"
    assert len(row.get("resumeApprovals") or []) == approvals


def _assert_extension_refused(deps) -> None:
    _request_extension(deps)
    signed = len(deps.authorization_signer.messages)
    with pytest.raises(s.SigningRefused) as e:
        s.approve_extension(deps, OPERATOR_B, "camp-1", 2)
    assert e.value.code == "ASSIGNMENT_MISMATCH"
    assert len(deps.authorization_signer.messages) == signed and "extensionApprovals" not in _row(deps)


# ── W1: a signed late joiner that leaves the registry ───────────────────────

LEAVE = pytest.mark.parametrize("how", ["deleted", "model-changed"])


@LEAVE
def test_resume_signs_after_a_signed_late_joiner_leaves_the_registry(joined, how):
    _leave_registry(joined, how)
    t.halt_campaign(joined, OPERATOR_A, "camp-1", 2, "operator check")
    signed = len(joined.authorization_signer.messages)
    status, _ = _resume_via_api(joined)
    assert status == 200 and _row(joined)["status"] == t.CAMPAIGN_RUNNING
    assert len(joined.authorization_signer.messages) == signed + 1
    assert _root_of(joined, 2) == bytes.fromhex(merkle.merkle_root(W2 + [NEW_VIN]))
    assert _row(joined)["authorizations"]["2"]["signedVinCount"] == len(W2) + 1


@LEAVE
def test_extension_signs_after_a_signed_late_joiner_leaves_the_registry(joined, how):
    _leave_registry(joined, how)
    _request_extension(joined)
    signed = len(joined.authorization_signer.messages)
    s.approve_extension(joined, OPERATOR_B, "camp-1", 2)
    assert len(joined.authorization_signer.messages) == signed + 1
    assert _root_of(joined, 2) == bytes.fromhex(merkle.merkle_root(W2 + [NEW_VIN]))
    assert _row(joined)["authorizations"]["2"]["signedVinCount"] == len(W2) + 1


@LEAVE
def test_job_is_a_no_op_after_a_signed_late_joiner_leaves_the_registry(joined, how):
    _leave_registry(joined, how)
    signed, before = len(joined.authorization_signer.messages), _root_of(joined, 2)
    assert api.handler(JOB, None) == {"reissued": []}
    assert len(joined.authorization_signer.messages) == signed and _root_of(joined, 2) == before


# ── W1: what the signed prefix does not cover still refuses ─────────────────


def test_a_vin_written_past_the_signed_count_that_is_not_in_the_registry_refuses(joined):
    joined.assignments.put("camp-1", 2, W2 + [NEW_VIN, EVIL])
    t.halt_campaign(joined, OPERATOR_A, "camp-1", 2, "operator check")
    _assert_resume_refused(joined)


def test_extension_refuses_a_vin_written_past_the_signed_count_outside_the_registry(joined):
    joined.assignments.put("camp-1", 2, W2 + [NEW_VIN, EVIL])
    _assert_extension_refused(joined)


def test_a_vin_inserted_before_the_signed_count_refuses_even_when_in_the_registry(joined):
    """OTHER_VIN is a registry VIN, so only the ``current[:m]`` root compare catches the changed prefix."""
    joined.cohort_source.vins_list = W1 + W2 + [NEW_VIN, OTHER_VIN]
    joined.assignments.put("camp-1", 2, W2 + [OTHER_VIN, NEW_VIN])
    t.halt_campaign(joined, OPERATOR_A, "camp-1", 2, "operator check")
    _assert_resume_refused(joined)


def test_extension_refuses_a_vin_inserted_before_the_signed_count(joined):
    joined.cohort_source.vins_list = W1 + W2 + [NEW_VIN, OTHER_VIN]
    joined.assignments.put("camp-1", 2, W2 + [OTHER_VIN, NEW_VIN])
    _assert_extension_refused(joined)


def test_a_stored_authorization_without_signed_vin_count_refuses(wired):
    """Nothing deployed stores one without it; reading it as ``m = count_N`` would accept it."""
    del _row(wired)["authorizations"]["2"]["signedVinCount"]
    t.halt_campaign(wired, OPERATOR_A, "camp-1", 2, "operator check")
    _assert_resume_refused(wired)


@pytest.mark.parametrize("bad", [len(W2) - 1, len(W2) + 1, True, "3"],
                         ids=["below-count", "past-the-assignment", "bool", "string"])
def test_a_signed_vin_count_outside_count_and_the_assignment_refuses(wired, bad):
    _row(wired)["authorizations"]["2"]["signedVinCount"] = bad
    _assert_extension_refused(wired)


def test_every_sign_kind_stores_the_signed_vin_count(joined):
    row = _row(joined)
    assert row["authorizations"]["1"]["signedVinCount"] == len(W1)               # start
    t.halt_campaign(joined, OPERATOR_A, "camp-1", 2, "operator check")
    assert _resume_via_api(joined)[0] == 200                                     # resume
    assert _row(joined)["authorizations"]["2"]["signedVinCount"] == len(W2) + 1
    _request_extension(joined)
    s.approve_extension(joined, OPERATOR_B, "camp-1", 2)                         # extension
    assert _row(joined)["authorizations"]["2"]["signedVinCount"] == len(W2) + 1


# ── W2: no late joiners, so wave N's tail must be empty ─────────────────────


@pytest.fixture
def no_late_joiners(deps, monkeypatch):
    _open_wave_2(deps, monkeypatch, late_joiners=False)
    assert _row(deps)["includeLateJoiners"] is False
    deps.cohort_source.calls.clear()
    deps.assignments.put("camp-1", 2, W2 + [EVIL])
    return deps


def test_resume_without_late_joiners_refuses_a_wave_n_tail_and_reads_no_registry(no_late_joiners):
    t.halt_campaign(no_late_joiners, OPERATOR_A, "camp-1", 2, "operator check")
    _assert_resume_refused(no_late_joiners)
    assert no_late_joiners.cohort_source.calls == []


def test_extension_without_late_joiners_refuses_a_wave_n_tail_and_reads_no_registry(no_late_joiners):
    _assert_extension_refused(no_late_joiners)
    assert no_late_joiners.cohort_source.calls == []
