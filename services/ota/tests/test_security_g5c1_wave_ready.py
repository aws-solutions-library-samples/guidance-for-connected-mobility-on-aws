# SPDX-License-Identifier: Apache-2.0
"""Security review G5 cycle 1 (wave membership, silent cars): ``WAVE_READY`` opens wave n only when every signed VIN
of wave n-1 is terminal, counting only those VINs in ``ota-vehicle-status``.

Wave 1 here holds ten VINs, signed over all ten (``signedVinCount`` 10); wave 2 is the fixture's three VINs.
"""
from __future__ import annotations

import pytest

from services.ota import merkle, ota_pb2
from services.ota import signing as s
from services.ota.tests.fakes import signed_messages
from services.ota.tests.fakes import NOW_MS, VehicleSeed, campaign_row, wave_ready
from services.ota.tests.test_signing import AUTH_W1, AUTH_W1_MSG, START_APPROVAL, W2_VINS, _assert_nothing_opened

MEMBERS = [f"MER000000000010{i:02d}" for i in range(1, 11)]
OUTSIDER = "MER00000000009999"
READY = {"type": "WaveReady", "campaignId": "camp-1", "wave": 2}


def _seed(deps, *, signed=MEMBERS, assigned=MEMBERS, terminal=10, failure_rate="0.0", signed_vin_count=10):
    msg = ota_pb2.WaveAuthorization()
    msg.CopyFrom(AUTH_W1_MSG)
    msg.vin_merkle_root = bytes.fromhex(merkle.merkle_root(signed))
    auth = dict(AUTH_W1, authorizationBytes=msg.SerializeToString())
    auth.pop("signedVinCount")
    if signed_vin_count is not None:
        auth["signedVinCount"] = signed_vin_count
    row = campaign_row("RUNNING", authorizations={"1": auth},
                       startApproval={"approvalId": START_APPROVAL, "sub": "op-b"},
                       **wave_ready(2, terminal=terminal, failure_rate=failure_rate))
    deps.campaigns.seed(row)
    deps.assignments.append("camp-1", 1, list(assigned))
    deps.assignments.append("camp-1", 2, list(W2_VINS))


def _status(deps, vins, state="INSTALLED", wave=1):
    for v in vins:
        deps.vehicle_status.seed(VehicleSeed(v, wave, state).row())


def _refused(deps, code):
    with pytest.raises(s.SigningRefused) as e:
        s.on_wave_ready(deps, READY)
    assert e.value.code == code
    assert signed_messages(deps) == [], "nothing may be signed"
    _assert_nothing_opened(deps, 2)


def test_one_silent_car_blocks_the_next_wave(deps):
    """(a) 9 of 10 terminal, the evidence agrees (9): WAVE_INCOMPLETE, nothing signed or published."""
    _seed(deps, terminal=9)
    _status(deps, MEMBERS[:9])
    _refused(deps, "WAVE_INCOMPLETE")


def test_every_car_terminal_signs_the_next_wave(deps):
    """(b) 10 of 10 terminal: wave 2 is signed and published."""
    _seed(deps)
    _status(deps, MEMBERS)
    auth = s.on_wave_ready(deps, READY)
    assert len(deps.authorization_signer.messages) == 1 and auth["wave"] == 2
    assert [r for r in deps.control.records if r.get("type") == "WaveOpened"]


def test_check_wave_ready_refuses_fewer_terminal_than_the_wave_size():
    """(a) at the function: counts and evidence agree on 9, the wave has 10."""
    row = campaign_row("RUNNING", **wave_ready(2, terminal=9))
    with pytest.raises(s.SigningRefused) as e:
        s.check_wave_ready(row, 2, {"terminal": 9, "failed": 0}, NOW_MS, 10)
    assert e.value.code == "WAVE_INCOMPLETE"
    s.check_wave_ready(campaign_row("RUNNING", **wave_ready(2, terminal=10)), 2, {"terminal": 10, "failed": 0},
                       NOW_MS, 10)


def test_non_member_installed_row_does_not_complete_the_wave(deps):
    """(c) 9 members + 1 outsider INSTALLED; the evidence (built from reporters) claims 10: refused."""
    _seed(deps, terminal=10)
    _status(deps, MEMBERS[:9] + [OUTSIDER])
    counts = s.count_wave_status(deps, "camp-1", 1, frozenset(MEMBERS))
    assert counts == {"terminal": 9, "failed": 0, "nonMembers": 1}
    _refused(deps, "EVIDENCE_MISMATCH")


def test_non_member_failed_row_does_not_change_the_failure_rate(deps):
    """(d) 10 members INSTALLED + 1 outsider FAILED: failure rate stays 0 and the wave opens."""
    _seed(deps)
    _status(deps, MEMBERS)
    _status(deps, [OUTSIDER], "FAILED")
    counts = s.count_wave_status(deps, "camp-1", 1, frozenset(MEMBERS))
    assert counts == {"terminal": 10, "failed": 0, "nonMembers": 1}
    s.on_wave_ready(deps, READY)
    assert len(deps.authorization_signer.messages) == 1


def test_changed_prefix_of_the_previous_wave_is_refused(deps):
    """(e) wave 1's assignment no longer hashes to its signed root: ASSIGNMENT_MISMATCH."""
    swapped = MEMBERS[:4] + [OUTSIDER] + MEMBERS[5:]
    _seed(deps, assigned=swapped)
    _status(deps, swapped)
    _refused(deps, "ASSIGNMENT_MISMATCH")


@pytest.mark.parametrize("count", [None, 0, 11, "10"], ids=["missing", "zero", "past-assignment", "string"])
def test_invalid_signed_vin_count_is_refused(deps, count):
    """(f) wave 1's authorization has no usable signedVinCount: ASSIGNMENT_MISMATCH."""
    _seed(deps, signed_vin_count=count)
    _status(deps, MEMBERS)
    _refused(deps, "ASSIGNMENT_MISMATCH")


def test_count_wave_status_requires_members(deps):
    with pytest.raises(TypeError):
        s.count_wave_status(deps, "camp-1", 1)  # type: ignore[call-arg]
