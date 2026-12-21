# SPDX-License-Identifier: Apache-2.0
"""F4f: every ``signer.sign`` appends one ``signLog`` entry in the same conditional store as the signature
(D28 match list), a refused store appends nothing, and a full ``signLog`` refuses before signing."""
from __future__ import annotations

import hashlib

import pytest

from services.ota import reconcile
from services.ota import signing as s
from services.ota import transitions as t
from services.ota.tests.fakes import signed_messages
from services.ota.tests.fakes import (
    NOW_MS,
    OPERATOR_A,
    OPERATOR_B,
    RELEASE_A,
    RELEASE_B,
    TARGETS,
    bundle_row,
    campaign_row,
)
from services.ota.tests.test_signing import FIRST_NOT_BEFORE, START_APPROVAL, W1_VINS, W2_VINS, _running

BID, VER = "meridian-m1", "5.0.0-rc"
DAY_MS = 24 * 3600 * 1000


def _log(deps) -> list[dict]:
    return deps.campaigns.item(campaignId="camp-1").get("signLog")


def _digest(m: bytes) -> str:
    return hashlib.sha256(m).hexdigest()


def _filler(n: int) -> list[dict]:
    return [{"kind": "waveReady", "ref": "9", "signedAtMs": 1, "sha256": "00"} for _ in range(n)]


def _open_wave_2(deps):
    return s.on_wave_ready(deps, {"type": "WaveReady", "campaignId": "camp-1", "wave": 2})


# ── each kind lands in signLog with the right fields ────────────────────────

def test_start_entry(deps):
    deps.campaigns.seed(campaign_row("CREATED"))
    deps.assignments.append("camp-1", 1, list(W1_VINS))
    deps.assignments.append("camp-1", 2, list(W2_VINS))
    t.request_start(deps, OPERATOR_A, "camp-1")
    approval = t.approve_start(deps, OPERATOR_B, "camp-1")
    assert _log(deps) == [{"kind": "start", "ref": "1", "signedAtMs": NOW_MS,
                           "sha256": _digest(deps.authorization_signer.messages[0]), "approvalId": approval["approvalId"]}]


def test_wave_ready_entry_in_the_same_store_as_the_authorization(deps):
    _running(deps)
    n = len(deps.campaigns.writes)
    _open_wave_2(deps)
    assert _log(deps) == [{"kind": "waveReady", "ref": "2", "signedAtMs": NOW_MS,
                           "sha256": _digest(deps.authorization_signer.messages[0])}]
    writes = deps.campaigns.writes[n:]
    assert len(writes) == 1, "the entry is written by the store that stores the signature, not a second write"
    assert _log(deps) in list(writes[0]["values"].values())
    assert any(isinstance(v, dict) and v.get("authorizationBytes") == deps.authorization_signer.messages[0]
               for v in writes[0]["values"].values())


def test_reissued_wave_keeps_both_entries(deps):
    _running(deps, includeLateJoiners=True)
    _open_wave_2(deps)
    s.reissue_for_late_joiners(deps, "camp-1", ["MER00000000000299"])
    log = _log(deps)
    assert [(e["kind"], e["ref"]) for e in log] == [("waveReady", "2"), ("cohortUpdated", "2")]
    assert [e["sha256"] for e in log] == [_digest(m) for m in deps.authorization_signer.messages]
    assert all("approvalId" not in e for e in log)


def test_extension_entry_carries_the_extension_approval_id(deps):
    _running(deps, wave2_ready=False)
    s.request_extension(deps, OPERATOR_A, "camp-1", 1, FIRST_NOT_BEFORE + 10 * DAY_MS)
    s.approve_extension(deps, OPERATOR_B, "camp-1", 1)
    row = deps.campaigns.item(campaignId="camp-1")
    assert row["signLog"] == [{"kind": "extension", "ref": "1", "signedAtMs": NOW_MS,
                               "sha256": _digest(deps.authorization_signer.messages[0]),
                               "approvalId": row["extensionApprovals"]["1"]["approvalId"]}]


def test_resume_entry_carries_the_resume_approval_id(deps):
    _running(deps, wave2_ready=False, haltHistory=[{"wave": 1, "kind": "OPERATOR", "decidedAtMs": NOW_MS - 50,
                                                    "holdIssuedAtMs": NOW_MS - 40, "clearedAtMs": NOW_MS - 10}],
             resumeApprovals=[{"approvalId": "resume-1", "sub": "sub-op-a", "kind": "OPERATOR", "waves": [1]}])
    s.sign_on_resume(deps, "camp-1", 1, approval_id="resume-1")
    assert _log(deps) == [{"kind": "resume", "ref": "1", "signedAtMs": NOW_MS,
                           "sha256": _digest(deps.authorization_signer.messages[0]), "approvalId": "resume-1"}]


@pytest.mark.parametrize("channel", ["DEV", "QA"])
def test_channel_publish_entries(deps, channel):
    deps.bundles.seed(bundle_row("DRAFT"))
    t.publish_rc(deps, RELEASE_A, BID, VER, channel)
    log = deps.bundles.item(bundleId=BID, version=VER)["signLog"]
    refs = [f"{channel}#{x['targetId']}" for x in TARGETS] + [f"{channel}#manifest"]
    assert log == [{"kind": "channelPublish", "ref": r, "signedAtMs": NOW_MS, "sha256": _digest(m)}
                   for r, m in zip(refs, deps.signer.messages)]
    assert len(log) == len(deps.signer.messages)


def test_promotion_entries_carry_the_promotion_approval_id(deps):
    deps.bundles.seed(bundle_row("QA"))
    t.request_promotion(deps, RELEASE_A, BID, VER)
    approval = t.approve_promotion(deps, RELEASE_B, BID, VER)
    log = deps.bundles.item(bundleId=BID, version=VER)["signLog"]
    refs = [f"PROD#{x['targetId']}" for x in TARGETS] + ["PROD#manifest"]
    assert log == [{"kind": "promotion", "ref": r, "signedAtMs": NOW_MS, "sha256": _digest(m),
                    "approvalId": approval["approvalId"]} for r, m in zip(refs, deps.signer.messages)]


def test_entries_from_real_writes_match_their_signatures(deps):
    """The rows the writers produce, fed to reconciliation, back exactly the signatures they made."""
    _running(deps, includeLateJoiners=True)
    _open_wave_2(deps)
    s.reissue_for_late_joiners(deps, "camp-1", ["MER00000000000299"])
    deps.bundles.seed(bundle_row("DRAFT"))
    t.publish_rc(deps, RELEASE_A, BID, VER, "DEV")
    rows_c = [deps.campaigns.item(campaignId="camp-1")]
    rows_b = [deps.bundles.item(bundleId=BID, version=VER)]
    entries = [e for row in rows_c for e in reconcile._sign_log_entries(row, reconcile.CAMPAIGN_KINDS, "c")]
    entries += [e for row in rows_b for e in reconcile._sign_log_entries(row, reconcile.BUNDLE_KINDS, "b")]
    assert len(entries) == len(signed_messages(deps)) == 5
    assert len(deps.authorization_signer.messages) == 2 and len(deps.signer.messages) == 3
    signs = [{"eventId": f"e{i}", "timeMs": NOW_MS, "principal": "p"} for i in range(5)]
    assert reconcile.match(signs, entries, "p") == []
    assert len(reconcile.match(signs + [{"eventId": "x", "timeMs": NOW_MS, "principal": "p"}], entries, "p")) == 1


# ── a refused store appends nothing ─────────────────────────────────────────

def test_refused_campaign_store_appends_nothing(deps):
    _running(deps)
    deps.campaigns.force_condition_failure = True
    with pytest.raises(s.SigningRefused):
        _open_wave_2(deps)
    assert len(deps.authorization_signer.messages) == 1 and deps.signer.messages == []
    assert _log(deps) is None


def test_refused_bundle_store_appends_nothing(deps):
    deps.bundles.seed(bundle_row("DRAFT", signLog=_filler(2)))
    deps.bundles.force_condition_failure = True
    with pytest.raises(t.TransitionRefused):
        t.publish_rc(deps, RELEASE_A, BID, VER, "QA")
    assert deps.bundles.item(bundleId=BID, version=VER)["signLog"] == _filler(2)


# ── 1000-entry cap: refused before signing ──────────────────────────────────

def test_full_campaign_sign_log_refuses_before_signing(deps):
    _running(deps, signLog=_filler(s.SIGN_LOG_MAX))
    with pytest.raises(s.SigningRefused) as e:
        _open_wave_2(deps)
    assert e.value.code == "SIGN_LOG_FULL"
    assert signed_messages(deps) == []
    assert len(_log(deps)) == s.SIGN_LOG_MAX
    assert "authorizations" in deps.campaigns.item(campaignId="camp-1")
    assert "2" not in deps.campaigns.item(campaignId="camp-1")["authorizations"]


def test_campaign_sign_log_one_below_the_cap_still_stores(deps):
    _running(deps, signLog=_filler(s.SIGN_LOG_MAX - 1))
    _open_wave_2(deps)
    assert len(_log(deps)) == s.SIGN_LOG_MAX
    assert _log(deps)[-1]["kind"] == "waveReady"


def test_full_bundle_sign_log_refuses_before_signing(deps):
    n = len(TARGETS) + 1
    deps.bundles.seed(bundle_row("DRAFT", signLog=_filler(s.SIGN_LOG_MAX - n + 1)))
    with pytest.raises(t.TransitionRefused) as e:
        t.publish_rc(deps, RELEASE_A, BID, VER, "QA")
    assert e.value.code == "SIGN_LOG_FULL"
    assert signed_messages(deps) == []


def test_bundle_sign_log_exactly_filled_still_stores(deps):
    n = len(TARGETS) + 1
    deps.bundles.seed(bundle_row("DRAFT", signLog=_filler(s.SIGN_LOG_MAX - n)))
    t.publish_rc(deps, RELEASE_A, BID, VER, "QA")
    assert len(deps.bundles.item(bundleId=BID, version=VER)["signLog"]) == s.SIGN_LOG_MAX


def test_store_refuses_a_sign_log_grown_past_the_cap_since_the_read(deps):
    """The cap is also a store condition: a concurrent append between the read and the store is not exceeded."""
    _running(deps, signLog=_filler(s.SIGN_LOG_MAX - 1))

    def grow(tbl):
        row = tbl.item(campaignId="camp-1")
        row["signLog"] = row["signLog"] + _filler(1)
        tbl.seed(row)
    deps.campaigns.before_write = grow
    with pytest.raises(s.SigningRefused) as e:
        _open_wave_2(deps)
    assert e.value.code == "STORE_CONDITION_FAILED"
    assert len(_log(deps)) == s.SIGN_LOG_MAX


def test_bundle_store_refuses_a_sign_log_grown_past_the_cap_since_the_read(deps):
    n = len(TARGETS) + 1
    deps.bundles.seed(bundle_row("DRAFT", signLog=_filler(s.SIGN_LOG_MAX - n)))

    def grow(tbl):
        row = tbl.item(bundleId=BID, version=VER)
        row["signLog"] = row["signLog"] + _filler(1)
        tbl.seed(row)
    deps.bundles.before_write = grow
    with pytest.raises(t.TransitionRefused) as e:
        t.publish_rc(deps, RELEASE_A, BID, VER, "QA")
    assert e.value.code == "CONDITION_FAILED"
    assert len(deps.bundles.item(bundleId=BID, version=VER)["signLog"]) == s.SIGN_LOG_MAX - n + 1
