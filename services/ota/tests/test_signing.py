# SPDX-License-Identifier: Apache-2.0
"""S18 / D28 / D29: wave-authorization signing triggers.

Reading used here (see hand-back): ``WaveReady {campaignId, wave: n}`` asks to open wave n; the evidence is
the row's ``WAVE_READY#<n>`` attribute, describing wave n-1, cross-checked against wave n-1's rows in
``ota-vehicle-status``.
"""
from __future__ import annotations

import base64

import pytest

from services.ota import approvals as ap
from services.ota import merkle
from services.ota import ota_pb2
from services.ota import signing as s
from services.ota import transitions as t
from services.ota.tests.fakes import signed_messages
from services.ota.tests.fakes import (
    DAY_MS,
    MANIFEST_PROD,
    NOW_MS,
    OPERATOR_A,
    OPERATOR_B,
    VehicleSeed,
    campaign_row,
    wave_ready,
)

W1_VINS = ["MER00000000000101", "MER00000000000102"]
W2_VINS = ["MER00000000000201", "MER00000000000202", "MER00000000000203"]
START_APPROVAL = "appr-start-1"
FIRST_NOT_BEFORE = NOW_MS - 2 * DAY_MS
AUTH_W1_MSG = ota_pb2.WaveAuthorization(
    campaign_id="camp-1", wave=1, manifest_sha256=bytes.fromhex(MANIFEST_PROD), model="meridian-m1",
    channel=ota_pb2.CHANNEL_PROD, vin_merkle_root=bytes.fromhex(merkle.merkle_root(W1_VINS)), not_before_ms=FIRST_NOT_BEFORE,
    not_after_ms=NOW_MS + 5 * DAY_MS, approval_id=START_APPROVAL, issued_at_ms=FIRST_NOT_BEFORE)
AUTH_W1 = {"wave": 1, "authorizationBytes": AUTH_W1_MSG.SerializeToString(), "signatureDer": b"c2ln",
           "firstNotBeforeMs": FIRST_NOT_BEFORE, "signedVinCount": len(W1_VINS)}   # wave 1's signed members


def _opened(deps) -> list[tuple[dict, ota_pb2.SignedWaveAuthorization]]:
    return [(r, ota_pb2.SignedWaveAuthorization.FromString(base64.b64decode(r["signedAuthorization"])))
            for r in deps.control.records if r.get("type") == "WaveOpened"]


def _assert_signed(deps, stored: dict, *, wave: int, vins: list[str], approval_id: str,
                   window_cap_ms: int = s.MAX_WAVE_WINDOW_MS, published: bool = True) -> ota_pb2.WaveAuthorization:
    """D30: parse what the signer received and check every field against the campaign row and the wave.
    The stored and published ``authorization_bytes`` are the signed bytes, byte for byte."""
    row = deps.campaigns.item(campaignId="camp-1")
    signed = deps.authorization_signer.messages[-1]
    a = ota_pb2.WaveAuthorization.FromString(signed)
    assert a.SerializeToString() == signed, "the signed bytes are exactly one serialized WaveAuthorization"
    assert a.campaign_id == row["campaignId"]
    assert a.wave == wave
    assert a.manifest_sha256 == bytes.fromhex(row["manifestSha256"])
    assert a.model == row["model"]
    assert a.channel == ota_pb2.Channel.Value("CHANNEL_" + row["channel"])
    assert a.vin_merkle_root == bytes.fromhex(merkle.merkle_root(vins))
    assert 0 < a.not_after_ms - a.not_before_ms <= window_cap_ms
    assert approval_id and a.approval_id == approval_id
    assert a.issued_at_ms == deps.now_ms()
    sig = b"sig:" + str(len(deps.authorization_signer.messages)).encode()   # FakeSigner's output for this call
    assert stored["wave"] == wave
    assert stored["authorizationBytes"] == signed and stored["signatureDer"] == sig
    assert row["authorizations"][str(wave)]["authorizationBytes"] == signed
    assert row["authorizations"][str(wave)]["signatureDer"] == sig
    if published:
        opened = _opened(deps)
        assert opened, "WaveOpened must be published after the store"
        rec, swa = opened[-1]
        assert rec["campaignId"] == "camp-1" and rec["wave"] == wave
        assert swa.authorization_bytes == signed and swa.signature_der == sig
    return a


def _running(deps, *, wave2_ready: bool = True, status: str = "RUNNING", **over):
    row = campaign_row(status, authorizations={"1": dict(AUTH_W1)},
                       startApproval={"approvalId": START_APPROVAL, "sub": OPERATOR_B.sub}, **over)
    if wave2_ready:
        row.update(wave_ready(2))
    deps.campaigns.seed(row)
    deps.assignments.append("camp-1", 1, list(W1_VINS))
    deps.assignments.append("camp-1", 2, list(W2_VINS))
    # Wave 1 outcome in the per-car table: 2 terminal (both INSTALLED), plus one wave-2 row; page size 2
    # forces the count to follow LastEvaluatedKey.
    for v in [VehicleSeed(W1_VINS[0], 1, "INSTALLED"), VehicleSeed(W1_VINS[1], 1, "INSTALLED"),
              VehicleSeed(W2_VINS[0], 2, "OFFERED")]:
        deps.vehicle_status.seed(v.row())


def _last_wave_open(deps, *, status: str = "RUNNING", **over):
    """``_running`` with the last wave (wave N = 2) opened by its READY, the control records cleared, then the
    row moved to *status* (HALTED halts wave 2). Late joiners go to wave N once it is open (spec Design 997)."""
    _running(deps, **over)
    s.on_wave_ready(deps, {"type": "WaveReady", "campaignId": "camp-1", "wave": 2})
    deps.control.records.clear()
    if status != "RUNNING":
        row = deps.campaigns.item(campaignId="camp-1")
        row["status"] = status
        if status == "HALTED":
            row["haltHistory"] = [{"wave": 2, "kind": "SYSTEM", "decidedAtMs": 1}]
        deps.campaigns.seed(row)


def _signed_auth(deps, index: int = -1) -> ota_pb2.WaveAuthorization:
    return ota_pb2.WaveAuthorization.FromString(deps.authorization_signer.messages[index])


def _halt_between_read_and_store(kind: str = "SYSTEM", wave: int = 2):
    def hook(tbl):
        row = tbl.item(campaignId="camp-1")
        row["status"] = "HALTED"
        row["haltHistory"] = row.get("haltHistory", []) + [{"wave": wave, "kind": kind, "decidedAtMs": NOW_MS}]
        tbl.seed(row)
    return hook


def _assert_nothing_opened(deps, wave: int, before_auth=None):
    assert [r for r in deps.control.records if r.get("type") == "WaveOpened"] == []
    assert deps.campaigns.item(campaignId="camp-1").get("authorizations", {}).get(str(wave)) == before_auth


# ── Wave open: evidence from the row ─────────────────────────────────────────


def test_wave_open_signs_when_row_evidence_passes(deps):
    _running(deps)
    auth = s.on_wave_ready(deps, {"type": "WaveReady", "campaignId": "camp-1", "wave": 2})
    assert len(deps.authorization_signer.messages) == 1
    a = _assert_signed(deps, auth, wave=2, vins=W2_VINS, approval_id=START_APPROVAL)
    assert a.not_before_ms <= a.issued_at_ms
    assert len(_opened(deps)) == 1
    assert deps.campaigns.item(campaignId="camp-1")["authorizations"]["2"]["firstNotBeforeMs"] == a.not_before_ms


def test_wave_open_store_is_conditional(deps):
    _running(deps)
    s.on_wave_ready(deps, {"type": "WaveReady", "campaignId": "camp-1", "wave": 2})
    assert deps.campaigns.writes and all(w["ConditionExpression"] for w in deps.campaigns.writes)


def test_bare_wave_ready_without_row_evidence_refused(deps):
    _running(deps, wave2_ready=False)
    with pytest.raises(s.SigningRefused) as e:
        s.on_wave_ready(deps, {"type": "WaveReady", "campaignId": "camp-1", "wave": 2})
    assert e.value.code == "NO_READY_EVIDENCE"
    assert signed_messages(deps) == []
    _assert_nothing_opened(deps, 2)


def test_wave_ready_record_content_is_ignored(deps):
    """Evidence carried in the Kafka record must not stand in for the row attribute."""
    _running(deps, wave2_ready=False)
    rec = {"type": "WaveReady", "campaignId": "camp-1", "wave": 2, **wave_ready(2)}
    with pytest.raises(s.SigningRefused):
        s.on_wave_ready(deps, rec)
    assert signed_messages(deps) == []


@pytest.mark.parametrize("evidence,code", [
    (wave_ready(2, failure_rate="0.20"), "EVIDENCE_FAILS_THRESHOLDS"),
    (wave_ready(2, critical=1), "EVIDENCE_FAILS_THRESHOLDS"),
    (wave_ready(2, terminal=1), "EVIDENCE_FAILS_THRESHOLDS"),
    (wave_ready(2, watch_end_ms=NOW_MS + 60_000), "WATCH_WINDOW_OPEN"),
], ids=["failure-rate", "critical-event", "too-few-terminal", "watch-window-open"])
def test_wave_open_refused_when_evidence_fails(deps, evidence, code):
    _running(deps, wave2_ready=False)
    deps.campaigns.seed(dict(deps.campaigns.item(campaignId="camp-1"), **evidence))
    with pytest.raises(s.SigningRefused) as e:
        s.on_wave_ready(deps, {"type": "WaveReady", "campaignId": "camp-1", "wave": 2})
    assert e.value.code == code
    assert signed_messages(deps) == []
    _assert_nothing_opened(deps, 2)


def test_wave_open_cross_checks_vehicle_status_table(deps):
    """D29: WAVE_READY#2 claims 2 terminal cars, but the per-car table shows 1 terminal and 1 FAILED."""
    _running(deps)
    deps.vehicle_status.seed(VehicleSeed(W1_VINS[1], 1, "FAILED").row())
    with pytest.raises(s.SigningRefused) as e:
        s.on_wave_ready(deps, {"type": "WaveReady", "campaignId": "camp-1", "wave": 2})
    assert e.value.code == "EVIDENCE_MISMATCH"
    assert signed_messages(deps) == []


def test_count_wave_status_follows_pagination(deps):
    _running(deps)
    deps.vehicle_status.seed(VehicleSeed("MER00000000000103", 1, "ROLLED_BACK").row())
    deps.vehicle_status.seed(VehicleSeed("MER00000000000104", 1, "DOWNLOADING").row())
    members = frozenset(W1_VINS + ["MER00000000000103", "MER00000000000104"])
    assert s.count_wave_status(deps, "camp-1", 1, members) == {"terminal": 3, "failed": 1}


@pytest.mark.parametrize("status,history", [
    ("HALTED", [{"wave": 1, "kind": "SYSTEM", "decidedAtMs": 1}]),
    ("CANCELLED", []),
    ("RUNNING", [{"wave": 2, "kind": "OPERATOR", "decidedAtMs": 1}]),  # open halt on the wave itself
], ids=["campaign-halted", "campaign-cancelled", "wave-halted"])
def test_wave_open_refused_when_halted_or_cancelled(deps, status, history):
    _running(deps, status=status, haltHistory=history)
    with pytest.raises(s.SigningRefused):
        s.on_wave_ready(deps, {"type": "WaveReady", "campaignId": "camp-1", "wave": 2})
    assert signed_messages(deps) == []
    _assert_nothing_opened(deps, 2)


# ── Late joiners ─────────────────────────────────────────────────────────────


def test_late_joiner_append_reissues_last_wave(deps):
    _running(deps, includeLateJoiners=True)
    s.on_wave_ready(deps, {"type": "WaveReady", "campaignId": "camp-1", "wave": 2})
    deps.control.records.clear()
    first = _signed_auth(deps)
    auth = s.reissue_for_late_joiners(deps, "camp-1", ["MER00000000000299"])
    assert deps.assignments.vins("camp-1", 2) == W2_VINS + ["MER00000000000299"]
    a = _assert_signed(deps, auth, wave=2, vins=W2_VINS + ["MER00000000000299"], approval_id=START_APPROVAL)
    assert a.vin_merkle_root != first.vin_merkle_root
    assert sorted(r["type"] for r in deps.control.records) == ["CohortUpdated", "WaveOpened"]


@pytest.mark.parametrize("status", ["HALTED", "CANCELLED"])
def test_late_joiner_append_on_halted_or_cancelled_wave_signs_nothing(deps, status):
    _last_wave_open(deps, includeLateJoiners=True, status=status)
    before = dict(deps.campaigns.item(campaignId="camp-1")["authorizations"])
    signed = len(deps.authorization_signer.messages)   # wave 2's open signature only
    assert s.reissue_for_late_joiners(deps, "camp-1", ["MER00000000000199"]) is None
    assert len(deps.authorization_signer.messages) == signed
    assert [r for r in deps.control.records if r["type"] == "WaveOpened"] == []
    assert deps.campaigns.item(campaignId="camp-1")["authorizations"] == before
    assert deps.assignments.vins("camp-1", 1) == W1_VINS, "late joiners never join wave 1"
    if status == "HALTED":
        assert "MER00000000000199" in deps.assignments.vins("camp-1", 2), "VIN is appended, signing waits for resume"


# ── Window extension ─────────────────────────────────────────────────────────


def test_extension_two_person_and_resigns(deps):
    _running(deps, wave2_ready=False)
    new_after = FIRST_NOT_BEFORE + 10 * DAY_MS
    s.request_extension(deps, OPERATOR_A, "camp-1", 1, new_after)
    auth = s.approve_extension(deps, OPERATOR_B, "camp-1", 1)
    assert len(deps.authorization_signer.messages) == 1
    stored = deps.campaigns.item(campaignId="camp-1")["extensionApprovals"]["1"]
    assert stored["sub"] == OPERATOR_B.sub and stored["approvalId"]
    a = _assert_signed(deps, auth, wave=1, vins=W1_VINS, approval_id=stored["approvalId"],
                       window_cap_ms=s.MAX_EXTENDED_WINDOW_MS)
    assert a.not_after_ms == new_after and a.issued_at_ms > AUTH_W1_MSG.issued_at_ms
    assert a.approval_id != START_APPROVAL, "an extension carries its own approval id"
    assert a.not_after_ms - auth["firstNotBeforeMs"] <= s.MAX_EXTENDED_WINDOW_MS
    assert auth["firstNotBeforeMs"] == FIRST_NOT_BEFORE


def test_extension_self_approval_refused(deps):
    _running(deps, wave2_ready=False)
    s.request_extension(deps, OPERATOR_A, "camp-1", 1, FIRST_NOT_BEFORE + 10 * DAY_MS)
    with pytest.raises(ap.ApprovalRefused):
        s.approve_extension(deps, OPERATOR_A, "camp-1", 1)
    assert signed_messages(deps) == []


def test_extension_capped_at_14_days_from_first_not_before(deps):
    _running(deps, wave2_ready=False)
    too_far = FIRST_NOT_BEFORE + s.MAX_EXTENDED_WINDOW_MS + 1
    with pytest.raises(s.SigningRefused) as e:
        s.request_extension(deps, OPERATOR_A, "camp-1", 1, too_far)
        s.approve_extension(deps, OPERATOR_B, "camp-1", 1)
    assert e.value.code == "EXTENSION_CAP"
    assert signed_messages(deps) == []


def test_extension_exactly_14_days_allowed(deps):
    _running(deps, wave2_ready=False)
    edge = FIRST_NOT_BEFORE + s.MAX_EXTENDED_WINDOW_MS
    s.request_extension(deps, OPERATOR_A, "camp-1", 1, edge)
    s.approve_extension(deps, OPERATOR_B, "camp-1", 1)
    assert _signed_auth(deps).not_after_ms == edge


def test_extension_of_halted_wave_signs_nothing(deps):
    _running(deps, wave2_ready=False)
    s.request_extension(deps, OPERATOR_A, "camp-1", 1, FIRST_NOT_BEFORE + 10 * DAY_MS)
    _halt_between_read_and_store(wave=1)(deps.campaigns)  # halted before approval
    with pytest.raises(s.SigningRefused):
        s.approve_extension(deps, OPERATOR_B, "camp-1", 1)
    assert signed_messages(deps) == []
    assert deps.campaigns.item(campaignId="camp-1")["authorizations"]["1"] == AUTH_W1


# ── Halt interleaved between read and store, per trigger (D29) ───────────────


def test_halt_interleave_wave_open(deps):
    _running(deps)
    deps.campaigns.before_write = _halt_between_read_and_store(wave=2)
    with pytest.raises(s.SigningRefused) as e:
        s.on_wave_ready(deps, {"type": "WaveReady", "campaignId": "camp-1", "wave": 2})
    assert e.value.code == "STORE_CONDITION_FAILED"
    _assert_nothing_opened(deps, 2)


def test_halt_interleave_late_joiner(deps):
    _last_wave_open(deps, includeLateJoiners=True)
    before = deps.campaigns.item(campaignId="camp-1")["authorizations"]["2"]
    deps.campaigns.before_write = _halt_between_read_and_store(wave=2)
    with pytest.raises(s.SigningRefused) as e:
        s.reissue_for_late_joiners(deps, "camp-1", ["MER00000000000199"])
    assert e.value.code == "STORE_CONDITION_FAILED"
    _assert_nothing_opened(deps, 2, before_auth=before)


def test_halt_interleave_extension(deps):
    _running(deps, wave2_ready=False)
    s.request_extension(deps, OPERATOR_A, "camp-1", 1, FIRST_NOT_BEFORE + 10 * DAY_MS)
    deps.campaigns.before_write = _halt_between_read_and_store(wave=1)
    with pytest.raises(s.SigningRefused) as e:
        s.approve_extension(deps, OPERATOR_B, "camp-1", 1)
    assert e.value.code == "STORE_CONDITION_FAILED"
    _assert_nothing_opened(deps, 1, before_auth=AUTH_W1)


def test_halt_interleave_resume(deps):
    """Resume cleared the halt (status RUNNING); a new system halt lands before the authorization is stored."""
    _running(deps, wave2_ready=False, haltHistory=[{"wave": 1, "kind": "OPERATOR", "decidedAtMs": 1,
                                                    "clearedAtMs": NOW_MS - 10}],
             resumeApprovals=[{"approvalId": "resume-1", "sub": "sub-op-a", "kind": "OPERATOR", "waves": [1]}])
    deps.campaigns.before_write = _halt_between_read_and_store(wave=1)
    with pytest.raises(s.SigningRefused) as e:
        s.sign_on_resume(deps, "camp-1", 1, approval_id="resume-1")
    assert e.value.code == "STORE_CONDITION_FAILED"
    _assert_nothing_opened(deps, 1, before_auth=AUTH_W1)


def test_resume_authorization_newer_than_hold(deps):
    _running(deps, wave2_ready=False, haltHistory=[{"wave": 1, "kind": "OPERATOR", "decidedAtMs": NOW_MS - 50,
                                                    "holdIssuedAtMs": NOW_MS - 40, "clearedAtMs": NOW_MS - 10}],
             resumeApprovals=[{"approvalId": "resume-1", "sub": "sub-op-a", "kind": "OPERATOR", "waves": [1]}])
    auth = s.sign_on_resume(deps, "camp-1", 1, approval_id="resume-1")
    a = _assert_signed(deps, auth, wave=1, vins=W1_VINS, approval_id="resume-1")
    assert a.issued_at_ms > NOW_MS - 40
    assert deps.campaigns.writes[-1]["ConditionExpression"]


def test_approve_start_signs_wave_1_only(deps):
    deps.campaigns.seed(campaign_row("CREATED"))
    deps.assignments.append("camp-1", 1, list(W1_VINS))
    deps.assignments.append("camp-1", 2, list(W2_VINS))
    t.request_start(deps, OPERATOR_A, "camp-1")
    t.approve_start(deps, OPERATOR_B, "camp-1")
    row = deps.campaigns.item(campaignId="camp-1")
    assert set(row["authorizations"]) == {"1"}
    assert len(deps.authorization_signer.messages) == 1
    _assert_signed(deps, row["authorizations"]["1"], wave=1, vins=W1_VINS,
                   approval_id=row["startApproval"]["approvalId"])


# ── D28: resume signs only through a resume approval row (T5.3c MUST 5) ─────


@pytest.mark.parametrize("approvals", [
    None,                                                                     # no resume approval row at all
    [{"approvalId": "resume-other", "sub": OPERATOR_A.sub, "kind": "SINGLE_OPERATOR", "waves": [1]}],
    [{"approvalId": "resume-1", "sub": OPERATOR_A.sub, "kind": "SINGLE_OPERATOR", "waves": [2]}],
], ids=["no-row", "other-approval-id", "other-wave"])
def test_sign_on_resume_refused_without_resume_approval_row(deps, approvals):
    over = {"resumeApprovals": approvals} if approvals is not None else {}
    _running(deps, wave2_ready=False, haltHistory=[{"wave": 1, "kind": "OPERATOR", "decidedAtMs": NOW_MS - 50,
                                                    "clearedAtMs": NOW_MS - 10}], **over)
    with pytest.raises(s.SigningRefused) as e:
        s.sign_on_resume(deps, "camp-1", 1, approval_id="resume-1")
    assert e.value.code == "NO_RESUME_APPROVAL"
    assert signed_messages(deps) == []
    _assert_nothing_opened(deps, 1, before_auth=AUTH_W1)


def test_resume_route_signs_with_its_recorded_approval_row(deps):
    _running(deps, wave2_ready=False, status="HALTED",
             haltHistory=[{"wave": 1, "kind": "OPERATOR", "decidedAtMs": NOW_MS - 50, "holdIssuedAtMs": NOW_MS - 40}])
    t.resume_campaign(deps, OPERATOR_A, "camp-1")
    row = deps.campaigns.item(campaignId="camp-1")
    approval = row["resumeApprovals"][-1]
    assert approval["sub"] == OPERATOR_A.sub and approval["kind"] and 1 in approval["waves"]
    _assert_signed(deps, row["authorizations"]["1"], wave=1, vins=W1_VINS, approval_id=approval["approvalId"],
                   window_cap_ms=s.MAX_EXTENDED_WINDOW_MS)
