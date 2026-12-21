# SPDX-License-Identifier: Apache-2.0
"""Review G5 cycle 2, ota-api Critical and W5 (spec Design "Cohort membership", D27 W1).

* The cohort remainder (resolved VINs beyond the wave sizes) is recorded at ``request_start`` in
  ``remainder.json`` and bound to the start hash as ``remainderRoot``; late joiners are
  resolved - assigned - remainder, so the job never adds the remainder to a wave.
* Late joiners go to the last wave (wave N) and only once wave N has an authorization.
* A tampered ``remainder.json`` makes the job refuse the campaign: nothing appended, nothing signed.
* W5: the assignment objects may be overwritten while the row is CREATED (a re-request after an edit), not after.
"""
from __future__ import annotations

import json

import pytest

from services.ota import api, cohort, merkle, ota_pb2
from services.ota import signing as s
from services.ota import transitions as t
from services.ota.tests.fakes import signed_messages
from services.ota.tests.fakes import OPERATOR_A, OPERATOR_B, VehicleSeed, campaign_row, wave_ready

W1 = ["MER00000000000101", "MER00000000000102"]
W2 = ["MER00000000000201", "MER00000000000202", "MER00000000000203"]
REST = ["MER00000000000301", "MER00000000000302", "MER00000000000303"]
COHORT_8 = W1 + W2 + REST
NEW_VIN = "MER00000000000401"
JOB = {"otaJob": "late-joiners"}


@pytest.fixture
def wired(deps, monkeypatch):
    monkeypatch.setattr(api, "_deps", deps)
    deps.cohort_source.vins_list = list(reversed(COHORT_8))
    return deps


def _row(deps) -> dict:
    return deps.campaigns.items[("camp-1",)]


def _started(deps):
    deps.campaigns.seed(campaign_row("CREATED", includeLateJoiners=True))
    t.request_start(deps, OPERATOR_A, "camp-1")
    t.approve_start(deps, OPERATOR_B, "camp-1")
    deps.control.records.clear()


def _open_wave_2(deps):
    _row(deps).update(wave_ready(2))
    for v in W1:
        deps.vehicle_status.seed(VehicleSeed(v, 1, "INSTALLED").row())
    s.on_wave_ready(deps, {"type": "WaveReady", "campaignId": "camp-1", "wave": 2})
    deps.control.records.clear()


def _root_of(deps, wave: int) -> bytes:
    signed = _row(deps)["authorizations"][str(wave)]["authorizationBytes"]
    return ota_pb2.WaveAuthorization.FromString(signed).vin_merkle_root


def test_request_records_the_remainder_bound_to_the_start_hash(wired):
    _started(wired)
    req = _row(wired)["startRequest"]
    assert wired.assignments.remainder("camp-1") == REST
    assert req["remainderRoot"] == merkle.merkle_root(REST)
    other = t.campaign_start_hash(campaign_row("CREATED", includeLateJoiners=True), req["waveRoots"], "00" * 32)
    assert req["contentHash"] != other, "remainderRoot must be inside the start hash"


def test_empty_remainder_is_recorded(wired):
    wired.cohort_source.vins_list = W1 + W2
    _started(wired)
    assert wired.assignments.remainder("camp-1") == []
    assert _row(wired)["startRequest"]["remainderRoot"] == cohort.EMPTY_REMAINDER_ROOT


def test_job_adds_and_signs_nothing_for_the_remainder(wired):
    _started(wired)
    signed = len(wired.authorization_signer.messages)
    assert api.handler(JOB, None) == {"reissued": []}
    _open_wave_2(wired)
    signed = len(wired.authorization_signer.messages)
    assert api.handler(JOB, None) == {"reissued": []}
    assert wired.assignments.vins("camp-1", 1) == W1
    assert wired.assignments.vins("camp-1", 2) == W2, "the remainder must not join a wave"
    assert len(wired.authorization_signer.messages) == signed
    assert wired.control.records == []


def test_registry_addition_waits_for_wave_n_then_joins_wave_n_and_is_signed(wired):
    _started(wired)
    wired.cohort_source.vins_list = COHORT_8 + [NEW_VIN]
    signed = len(wired.authorization_signer.messages)
    assert api.handler(JOB, None) == {"reissued": []}
    assert wired.assignments.vins("camp-1", 1) == W1, "nothing is appended before wave N opens"
    assert len(wired.authorization_signer.messages) == signed and wired.control.records == []
    _open_wave_2(wired)
    assert api.handler(JOB, None) == {"reissued": ["camp-1"]}
    assert wired.assignments.vins("camp-1", 1) == W1
    assert wired.assignments.vins("camp-1", 2) == W2 + [NEW_VIN]
    assert _root_of(wired, 2) == bytes.fromhex(merkle.merkle_root(W2 + [NEW_VIN]))
    assert [r["type"] for r in wired.control.records] == ["CohortUpdated", "WaveOpened"]
    assert all(r["wave"] == 2 for r in wired.control.records if "wave" in r)


@pytest.mark.parametrize("tamper", [REST[:2], REST + [NEW_VIN], None], ids=["drop", "add", "delete"])
def test_tampered_remainder_refuses_the_campaign_nothing_signed(wired, capsys, tamper):
    _started(wired)
    _open_wave_2(wired)
    wired.cohort_source.vins_list = COHORT_8 + [NEW_VIN]
    if tamper is None:
        wired.assignments.remainders.pop("camp-1")
    else:
        wired.assignments.remainders["camp-1"] = tamper
    auths = json.dumps(_row(wired)["authorizations"], sort_keys=True, default=str)
    signed = len(wired.authorization_signer.messages)
    assert api.handler(JOB, None) == {"reissued": [], "refused": ["camp-1"]}
    assert wired.assignments.vins("camp-1", 2) == W2
    assert len(wired.authorization_signer.messages) == signed and wired.control.records == []
    assert json.dumps(_row(wired)["authorizations"], sort_keys=True, default=str) == auths
    emf = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{")]
    assert any(e.get("LateJoinerRefused") == 1 and e.get("code") == "REMAINDER_MISMATCH" for e in emf)


def test_tampered_remainder_refuses_the_start_approval(wired):
    wired.campaigns.seed(campaign_row("CREATED", includeLateJoiners=True))
    t.request_start(wired, OPERATOR_A, "camp-1")
    wired.assignments.remainders["camp-1"] = REST[:2]
    with pytest.raises(cohort.CohortRefused) as e:
        t.approve_start(wired, OPERATOR_B, "camp-1")
    assert e.value.code == "ASSIGNMENT_CHANGED"
    assert signed_messages(wired) == [] and _row(wired)["status"] == t.CAMPAIGN_START_REQUESTED


def test_reissue_refuses_before_wave_n_is_open_nothing_appended(wired):
    _started(wired)
    with pytest.raises(s.SigningRefused) as e:
        s.reissue_for_late_joiners(wired, "camp-1", [NEW_VIN])
    assert e.value.code == "WAVE_NOT_OPEN"
    assert wired.assignments.vins("camp-1", 1) == W1 and wired.assignments.vins("camp-1", 2) == W2
    assert len(wired.authorization_signer.messages) == 1   # wave 1's start signature only


def test_edit_in_start_requested_then_rerequest_starts_over_the_new_roots(wired):
    wired.campaigns.seed(campaign_row("CREATED", includeLateJoiners=True))
    t.request_start(wired, OPERATOR_A, "camp-1")
    t.update_campaign(wired, OPERATOR_A, "camp-1", {"waves": [{"wave": 1, "size": 3, "ratePerSecond": 5},
                                                              {"wave": 2, "size": 2, "ratePerSecond": 5}]})
    req = t.request_start(wired, OPERATOR_A, "camp-1")
    ordered = sorted(COHORT_8)
    new_w1, new_w2, new_rest = ordered[:3], ordered[3:5], ordered[5:]
    assert wired.assignments.vins("camp-1", 1) == new_w1 and wired.assignments.vins("camp-1", 2) == new_w2
    assert wired.assignments.remainder("camp-1") == new_rest
    assert req["waveRoots"] == {"1": merkle.merkle_root(new_w1), "2": merkle.merkle_root(new_w2)}
    t.approve_start(wired, OPERATOR_B, "camp-1")
    assert _row(wired)["status"] == t.CAMPAIGN_RUNNING
    assert _root_of(wired, 1) == bytes.fromhex(merkle.merkle_root(new_w1))


@pytest.mark.parametrize("status", ["START_REQUESTED", "RUNNING", "HALTED", "CANCELLED"])
def test_assignments_are_not_overwritten_once_the_row_left_created(wired, status):
    wired.campaigns.seed(campaign_row(status, includeLateJoiners=True))
    wired.assignments.put("camp-1", 1, W1)
    wired.assignments.put_remainder("camp-1", REST)
    with pytest.raises(cohort.CohortRefused) as e:
        cohort.write_assignments(wired, "camp-1", [["MER00000000000999"]], [])
    assert e.value.code == "ASSIGNMENT_FROZEN"
    assert wired.assignments.vins("camp-1", 1) == W1 and wired.assignments.remainder("camp-1") == REST


def test_request_racing_a_start_does_not_overwrite_the_running_assignment(wired):
    """request_start read CREATED, then the row went RUNNING before the write: the fresh read refuses."""
    _started(wired)
    stale = dict(_row(wired), status=t.CAMPAIGN_CREATED)
    real_get = wired.campaigns.get_item
    calls = {"n": 0}

    def get_item(**kw):
        calls["n"] += 1
        return {"Item": dict(stale)} if calls["n"] == 1 else real_get(**kw)
    wired.campaigns.get_item = get_item
    wired.cohort_source.vins_list = COHORT_8 + [NEW_VIN]
    with pytest.raises(cohort.CohortRefused) as e:
        t.request_start(wired, OPERATOR_A, "camp-1")
    assert e.value.code == "ASSIGNMENT_FROZEN"
    assert wired.assignments.vins("camp-1", 1) == W1 and wired.assignments.remainder("camp-1") == REST
