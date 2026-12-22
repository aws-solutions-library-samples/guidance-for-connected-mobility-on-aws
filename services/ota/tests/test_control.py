# SPDX-License-Identifier: Apache-2.0
"""OTA API non-HTTP entry points (review G5 cycle 1, ota-api Critical 2): the ``ota-control`` mapping opens later
waves on ``<campaignId>#<wave>#READY`` (D27 W1, D28 W1), the 15-minute job re-issues for late joiners (Design
"Cohort membership"), and an event of any other shape raises so a batch is never acknowledged and dropped.
"""
from __future__ import annotations

import base64

import pytest

from services.ota import api, cohort, control
from services.ota import signing as s
from services.ota.tests.fakes import signed_messages
from services.ota.tests.fakes import REGISTRY_VINS, REGISTRY_WAVE_COUNTS, REGISTRY_WAVE_ROOTS, kafka_control_event
from services.ota.tests.test_signing import (
    START_APPROVAL,
    W1_VINS,
    W2_VINS,
    _assert_signed,
    _last_wave_open,
    _opened,
    _running,
)

NEW_VIN = "MER00000000000301"


@pytest.fixture
def wired(deps, monkeypatch):
    monkeypatch.setattr(api, "_deps", deps)
    return deps


# ── dispatch ─────────────────────────────────────────────────────────────────


def test_ready_record_reaches_on_wave_ready_and_signs_wave_2(wired):
    _running(wired)
    out = api.handler(kafka_control_event("camp-1#2#READY"), None)
    assert out == {"opened": 1, "ignored": 0}
    assert len(wired.authorization_signer.messages) == 1
    stored = wired.campaigns.item(campaignId="camp-1")["authorizations"]["2"]
    _assert_signed(wired, stored, wave=2, vins=W2_VINS, approval_id=START_APPROVAL)


def test_ready_value_is_not_read(wired):
    """D28 W1: the record is a wake-up; a value naming another campaign/wave changes nothing."""
    _running(wired)
    api.handler(kafka_control_event("camp-1#2#READY", value={"campaignId": "other", "wave": 9}), None)
    (rec, _), = _opened(wired)
    assert rec["campaignId"] == "camp-1" and rec["wave"] == 2


def test_duplicate_ready_signs_once(wired):
    _running(wired)
    out = api.handler(kafka_control_event("camp-1#2#READY", "camp-1#2#READY"), None)
    assert out == {"opened": 1, "ignored": 0} and len(wired.authorization_signer.messages) == 1


@pytest.mark.parametrize("key", ["camp-1#2#HALT", "camp-1#2#OPEN", "camp-1#CANCEL", "camp-1#COHORT"])
def test_known_non_ready_keys_are_ignored(wired, key):
    _running(wired)
    assert api.handler(kafka_control_event(key), None) == {"opened": 0, "ignored": 1}
    assert signed_messages(wired) == [] and wired.control.records == []


@pytest.mark.parametrize("key", ["camp-1#2#BOGUS", "camp-1", "camp-1#x#READY", "camp-1#0#READY", "#READY",
                                 "camp-1#READY"])
def test_unknown_or_malformed_key_raises(wired, key):
    _running(wired)
    with pytest.raises(control.ControlRecordError):
        api.handler(kafka_control_event(key), None)
    assert signed_messages(wired) == []


def test_undecodable_key_raises(wired):
    event = kafka_control_event("camp-1#2#READY")
    event["records"]["ota-control-0"][0]["key"] = "%%%not-base64%%%"
    with pytest.raises(control.ControlRecordError):
        api.handler(event, None)


def test_unknown_key_after_a_ready_still_raises(wired):
    """The batch fails as a whole: the mapping retries it (the READY re-run is a no-op)."""
    _running(wired)
    with pytest.raises(control.ControlRecordError):
        api.handler(kafka_control_event("camp-1#2#READY", "camp-1#2#NEW"), None)


def test_refusal_from_on_wave_ready_propagates(wired):
    _running(wired, wave2_ready=False)
    with pytest.raises(s.SigningRefused) as e:
        api.handler(kafka_control_event("camp-1#2#READY"), None)
    assert e.value.code == "NO_READY_EVIDENCE"
    assert signed_messages(wired) == []


@pytest.mark.parametrize("event", [None, {}, {"eventSource": "aws:sqs", "Records": []}, {"otaJob": "other"},
                                   {"source": "aws.events", "detail-type": "Scheduled Event"}, []])
def test_unknown_event_shape_raises(wired, event):
    with pytest.raises(ValueError):
        api.handler(event, None)


def test_http_events_still_route_to_the_api(wired):
    out = api.handler({"httpMethod": "GET", "resource": "/nope"}, None)
    assert out["statusCode"] == 404


# ── late joiners ─────────────────────────────────────────────────────────────


def _late_campaign(deps, cid: str = "camp-1", *, status: str = "RUNNING", flag: bool = True):
    """A started campaign whose last wave (wave N = 2) is open, with the start-time remainder stored and bound
    (REGISTRY_VINS fill the waves exactly, so the remainder is empty)."""
    _last_wave_open(deps, status=status, includeLateJoiners=flag,
                    startRequest={"remainderRoot": cohort.EMPTY_REMAINDER_ROOT,
                                  "waveRoots": dict(REGISTRY_WAVE_ROOTS),
                                  "waveCounts": dict(REGISTRY_WAVE_COUNTS)})
    deps.assignments.put_remainder("camp-1", [])
    if cid != "camp-1":
        row = deps.campaigns.item(campaignId="camp-1")
        deps.campaigns.items.pop(("camp-1",))
        row["campaignId"] = cid
        deps.campaigns.seed(row)
        for w, vins in ((1, W1_VINS), (2, W2_VINS)):
            deps.assignments.waves[(cid, w)] = deps.assignments.waves.pop(("camp-1", w))
        deps.assignments.remainders[cid] = deps.assignments.remainders.pop("camp-1")


def test_late_joiner_job_reissues_only_new_vins_of_running_flagged_campaigns(wired, monkeypatch):
    _late_campaign(wired, "camp-2", flag=False)
    _late_campaign(wired, "camp-3", status="HALTED")
    _late_campaign(wired, "camp-1")
    wired.cohort_source.vins_list = list(REGISTRY_VINS) + [NEW_VIN]
    calls = []
    monkeypatch.setattr(s, "reissue_for_late_joiners", lambda d, cid, vins: calls.append((cid, list(vins))))
    out = api.handler({"otaJob": "late-joiners"}, None)
    assert calls == [("camp-1", [NEW_VIN])]
    assert out == {"reissued": ["camp-1"]}


def test_late_joiner_job_skips_campaign_with_no_new_vins(wired, monkeypatch):
    _late_campaign(wired)
    calls = []
    monkeypatch.setattr(s, "reissue_for_late_joiners", lambda d, cid, vins: calls.append((cid, vins)))
    assert api.handler({"otaJob": "late-joiners"}, None) == {"reissued": []}
    assert calls == []


def test_late_joiner_job_resigns_last_wave_over_the_new_root(wired):
    _late_campaign(wired)
    wired.cohort_source.vins_list = list(REGISTRY_VINS) + [NEW_VIN]
    api.handler({"otaJob": "late-joiners"}, None)
    assert wired.assignments.vins("camp-1", 1) == W1_VINS
    assert wired.assignments.vins("camp-1", 2) == W2_VINS + [NEW_VIN]   # wave N, never wave 1
    assert [r["type"] for r in wired.control.records] == ["CohortUpdated", "WaveOpened"]
    rec, swa = _opened(wired)[-1]
    assert rec["wave"] == 2
    assert base64.b64decode(rec["signedAuthorization"])


def test_late_joiner_job_raises_after_trying_every_campaign(wired, monkeypatch):
    _late_campaign(wired, "camp-2")
    _late_campaign(wired, "camp-1")
    wired.cohort_source.vins_list = list(REGISTRY_VINS) + [NEW_VIN]
    calls = []

    def reissue(d, cid, vins):
        calls.append(cid)
        if cid == "camp-1":
            raise s.SigningRefused("STORE_CONDITION_FAILED", "raced")
    monkeypatch.setattr(s, "reissue_for_late_joiners", reissue)
    with pytest.raises(RuntimeError, match="camp-1"):
        api.handler({"otaJob": "late-joiners"}, None)
    assert sorted(calls) == ["camp-1", "camp-2"]
