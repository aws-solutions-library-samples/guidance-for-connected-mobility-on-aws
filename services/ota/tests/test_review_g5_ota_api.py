# SPDX-License-Identifier: Apache-2.0
"""Review G5 cycle 1, slice "ota-api": S5 against the tested rc manifest (D26 W3), late joiners re-signed until
the signed root is the assignment's, the D28/D30 mutation cases, VIN charset, and ``ota_sign_unstored`` lines."""
from __future__ import annotations

import copy
import hashlib
import json

import pytest

from services.ota import approvals as ap
from services.ota import merkle
from services.ota import signing as s
from services.ota import transitions as t
from services.ota.tests.fakes import signed_messages
from services.ota.tests.fakes import (
    NOW_MS,
    RC_RELEASE,
    RELEASE_A,
    RELEASE_B,
    bundle_row,
    campaign_row,
    sil_pass,
    wave_ready,
)
from services.ota.tests.test_signing import W1_VINS, W2_VINS, _last_wave_open, _running, _signed_auth

BID, VER = "meridian-m1", "5.0.0-rc"


def _unstored(capsys) -> list[dict]:
    lines = [json.loads(x) for x in capsys.readouterr().out.splitlines() if x.startswith("{")]
    return [x for x in lines if x.get("event") == "ota_sign_unstored"]


# ── S5: PROD entries compared with the tested rc manifest, before any sign ──


def _rc_with(mutate) -> dict:
    """A QA release whose manifest/headers differ from the catalog rows; digest and SiL results follow it."""
    release = copy.deepcopy(RC_RELEASE)
    manifest = json.loads(release["manifestBytes"])
    mutate(manifest, release)
    data = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
    digest = hashlib.sha256(data).hexdigest()
    release.update(manifestBytes=data, manifestSha256=digest)
    return {"signedReleases": {"QA": release}, "rcManifestSha256": digest, "silResults": sil_pass(digest)}


def _other_artifact_key(manifest, _release):
    manifest["artifacts"][0]["artifactKey"] = "ota/artifacts/meridian-m1/BMS/2.0.9.bin"


def _other_sha(manifest, _release):
    manifest["artifacts"][1]["sha256"] = "99" * 32


def _other_header_digest(manifest, release):
    hb = release["headers"][0]["headerBytes"][:-32] + b"\x77" * 32
    release["headers"][0]["headerBytes"] = hb
    manifest["artifacts"][0]["headerSha256"] = hashlib.sha256(hb).hexdigest()


@pytest.mark.parametrize("mutate", [_other_artifact_key, _other_sha, _other_header_digest],
                         ids=["artifact-key", "sha256", "header-data-digest"])
def test_s5_qa_manifest_differing_from_catalog_refused_nothing_signed(deps, mutate):
    deps.bundles.seed(bundle_row("QA", **_rc_with(mutate)))
    t.request_promotion(deps, RELEASE_A, BID, VER)
    with pytest.raises(ap.PromotionRefused) as e:
        t.approve_promotion(deps, RELEASE_B, BID, VER)
    assert e.value.code == "TARGETS_DIFFER"
    assert signed_messages(deps) == []
    assert deps.bundles.item(bundleId=BID, version=VER)["status"] == "PROD_REQUESTED"


@pytest.mark.parametrize("over,code", [
    ({"signedReleases": None}, "NO_RC_RELEASE"),
    ({"rcManifestSha256": "cc" * 32, "silResults": sil_pass("cc" * 32)}, "RC_MANIFEST_MISMATCH"),
], ids=["no-qa-release", "qa-bytes-not-rc-digest"])
def test_s5_without_the_tested_rc_manifest_refused(deps, over, code):
    deps.bundles.seed(bundle_row("QA", **over))
    t.request_promotion(deps, RELEASE_A, BID, VER)
    with pytest.raises(t.OtaRefused) as e:
        t.approve_promotion(deps, RELEASE_B, BID, VER)
    assert e.value.code == code
    assert signed_messages(deps) == []


# ── Late joiners: re-sign whenever the signed root is not the assignment's ──


def test_late_joiner_retry_after_failed_store_signs_root_with_the_vin(deps, capsys):
    _last_wave_open(deps, includeLateJoiners=True)
    deps.campaigns.force_condition_failure = True
    with pytest.raises(s.SigningRefused) as e:
        s.reissue_for_late_joiners(deps, "camp-1", ["MER00000000000199"])
    assert e.value.code == "STORE_CONDITION_FAILED"
    assert "MER00000000000199" in deps.assignments.vins("camp-1", 2)
    assert deps.assignments.vins("camp-1", 1) == W1_VINS
    auth = s.reissue_for_late_joiners(deps, "camp-1", ["MER00000000000199"])   # nothing left to append
    assert auth is not None
    assert _signed_auth(deps).vin_merkle_root == bytes.fromhex(merkle.merkle_root(W2_VINS + ["MER00000000000199"]))
    assert deps.campaigns.item(campaignId="camp-1")["authorizations"]["2"]["authorizationBytes"] == \
        deps.authorization_signer.messages[-1]


def test_late_joiner_signs_nothing_when_signed_root_is_current(deps):
    _last_wave_open(deps, includeLateJoiners=True)
    s.reissue_for_late_joiners(deps, "camp-1", ["MER00000000000199"])
    signed = len(deps.authorization_signer.messages)
    assert s.reissue_for_late_joiners(deps, "camp-1", ["MER00000000000199"]) is None
    assert len(deps.authorization_signer.messages) == signed


def test_late_joiner_vin_outside_printable_ascii_refused_before_append(deps):
    _running(deps, includeLateJoiners=True, wave2_ready=False)
    with pytest.raises(s.SigningRefused) as e:
        s.reissue_for_late_joiners(deps, "camp-1", ["MER 0000000000199"])
    assert e.value.code == "INVALID_VINS"
    assert deps.assignments.vins("camp-1", 1) == W1_VINS and signed_messages(deps) == []


# ── D28 / D30 mutation cases ─────────────────────────────────────────────────


def test_evidence_written_before_watch_window_end_refused():
    """D28: ``writtenAtMs < watchWindowEndMs <= now`` produces no signature (mutant: drop ``written < watch_end``)."""
    ev = wave_ready(2, watch_end_ms=NOW_MS - 1000)
    ev["WAVE_READY#2"]["writtenAtMs"] = NOW_MS - 2000
    with pytest.raises(s.SigningRefused) as e:
        s.check_wave_ready(campaign_row("RUNNING", **ev), 2, {"terminal": 2, "failed": 0}, NOW_MS, 2)
    assert e.value.code == "WATCH_WINDOW_OPEN"


def test_evidence_written_before_watch_window_end_signs_nothing(deps):
    _running(deps, wave2_ready=False)
    ev = wave_ready(2, watch_end_ms=NOW_MS - 1000)
    ev["WAVE_READY#2"]["writtenAtMs"] = NOW_MS - 2000
    deps.campaigns.seed(dict(deps.campaigns.item(campaignId="camp-1"), **ev))
    with pytest.raises(s.SigningRefused):
        s.on_wave_ready(deps, {"type": "WaveReady", "campaignId": "camp-1", "wave": 2})
    assert signed_messages(deps) == []


def test_resume_authorization_issued_after_a_hold_stamped_in_the_future(deps):
    """D30: an operator halt stamped ``newest + 1`` can be ``>= now``; the resume is issued at ``hold + 1``."""
    hold = NOW_MS + 5
    _running(deps, wave2_ready=False, haltHistory=[{"wave": 1, "kind": "OPERATOR", "decidedAtMs": NOW_MS - 50,
                                                    "holdIssuedAtMs": hold, "clearedAtMs": NOW_MS - 10}],
             resumeApprovals=[{"approvalId": "resume-1", "sub": "sub-op-a", "kind": "OPERATOR", "waves": [1]}])
    s.sign_on_resume(deps, "camp-1", 1, approval_id="resume-1")
    assert _signed_auth(deps).issued_at_ms == hold + 1


def test_resume_authorization_issued_after_a_hold_stamped_now(deps):
    _running(deps, wave2_ready=False, haltHistory=[{"wave": 1, "kind": "OPERATOR", "decidedAtMs": NOW_MS - 50,
                                                    "holdIssuedAtMs": NOW_MS, "clearedAtMs": NOW_MS - 10}],
             resumeApprovals=[{"approvalId": "resume-1", "sub": "sub-op-a", "kind": "OPERATOR", "waves": [1]}])
    s.sign_on_resume(deps, "camp-1", 1, approval_id="resume-1")
    assert _signed_auth(deps).issued_at_ms == NOW_MS + 1


# ── VIN charset (Java twin: F2b) ─────────────────────────────────────────────


@pytest.mark.parametrize("vin", ["MER 0000000000101", "MER\t000000000101", "MER\x7f00000000101", "MERé0000000101",
                                 ""], ids=["space", "tab", "del", "non-ascii", "empty"])
def test_merkle_refuses_vin_outside_printable_ascii(vin):
    with pytest.raises(merkle.InvalidVin):
        merkle.leaf_hash(vin)
    with pytest.raises(ValueError):
        merkle.merkle_root(["MER00000000000101", vin])


def test_merkle_accepts_printable_ascii_bounds():
    merkle.merkle_root(["!" + "A" * 15 + "~"])


# ── ota_sign_unstored: a refused store after signer.sign is logged ───────────


def test_sign_store_publish_refused_store_logs_unstored(deps, capsys):
    _running(deps)
    deps.campaigns.force_condition_failure = True
    with pytest.raises(s.SigningRefused):
        s.on_wave_ready(deps, {"type": "WaveReady", "campaignId": "camp-1", "wave": 2})
    lines = _unstored(capsys)
    assert len(lines) == 1 and len(deps.authorization_signer.messages) == 1
    assert lines[0]["sha256"] == hashlib.sha256(deps.authorization_signer.messages[0]).hexdigest()
    assert lines[0]["kind"] == "waveAuthorization" and lines[0]["campaignId"] == "camp-1"
    assert lines[0]["signedAtMs"] == deps.now_ms()


def _assert_release_unstored(lines, deps, channel):
    assert {x["sha256"] for x in lines} == {hashlib.sha256(m).hexdigest() for m in deps.signer.messages}
    assert len(lines) == len(deps.signer.messages) == 3
    assert deps.authorization_signer.messages == [], "a release is signed with the release key only"
    assert {x["kind"] for x in lines} == {"manifest", "header"}
    assert all(x["bundleId"] == BID and x["version"] == VER and x["channel"] == channel
               and x["signedAtMs"] == deps.now_ms() for x in lines)


def test_publish_rc_refused_store_logs_unstored(deps, capsys):
    deps.bundles.seed(bundle_row("DRAFT"))
    deps.bundles.force_condition_failure = True
    with pytest.raises(t.TransitionRefused):
        t.publish_rc(deps, RELEASE_A, BID, VER, "QA")
    _assert_release_unstored(_unstored(capsys), deps, "QA")


def test_approve_promotion_refused_store_logs_unstored(deps, capsys):
    deps.bundles.seed(bundle_row("QA"))
    t.request_promotion(deps, RELEASE_A, BID, VER)
    deps.bundles.force_condition_failure = True
    with pytest.raises(t.TransitionRefused):
        t.approve_promotion(deps, RELEASE_B, BID, VER)
    _assert_release_unstored(_unstored(capsys), deps, "PROD")
