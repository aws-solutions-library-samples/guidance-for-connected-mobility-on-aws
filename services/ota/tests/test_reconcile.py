# SPDX-License-Identifier: Apache-2.0
"""T5.3 Accept: ``kms:Sign`` reconciliation (D26 W1, D27 W4, D28 match list). Clients are stubs; the real
CloudTrail event shape is checked live by T5.6."""
from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from services.ota import reconcile

ACCOUNT = "123456789012"
KEY_ARN = f"arn:aws:kms:us-west-2:{ACCOUNT}:key/1111aaaa-2222-bbbb-3333-cccc4444dddd"        # release key
AUTH_KEY_ARN = f"arn:aws:kms:us-west-2:{ACCOUNT}:key/5555eeee-6666-ffff-7777-0000aaaabbbb"   # wave authorizations
ROLE, FUNC = "cms-staging-ota-api-us-west-2", "cms-staging-ota-api"
SESSION = f"arn:aws:sts::{ACCOUNT}:assumed-role/{ROLE}/{FUNC}"
OTHER = f"arn:aws:sts::{ACCOUNT}:assumed-role/SomeAdmin/someone"
LOG_GROUP = "/aws/lambda/cms-staging-ota-api"
START = 1_765_000_800_000            # 2025-12-06T06:00:00Z, a 15-minute boundary
END = START + reconcile.BUCKET_MS
T = START + 300_000                  # a sign time inside the bucket


def iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sign_event(eid: str, ms: int, principal: str = SESSION, key: str = AUTH_KEY_ARN) -> dict:
    """A CloudTrail Sign event; the default key is the wave-authorization key (campaign rows), bundle-row tests pass
    ``key=KEY_ARN`` (the release key)."""
    detail = {"eventID": eid, "eventTime": iso(ms), "eventName": "Sign", "userIdentity": {"arn": principal},
              "requestParameters": {"keyId": key, "signingAlgorithm": "ECDSA_SHA_256", "messageType": "RAW"}}
    return {"EventId": eid, "EventName": "Sign", "Resources": [{"ResourceType": "AWS::KMS::Key", "ResourceName": key}],
            "CloudTrailEvent": json.dumps(detail)}


class CloudTrail:
    def __init__(self, pages: list[list[dict]]):
        self.pages, self.calls = pages, []

    def lookup_events(self, **kw):
        self.calls.append(kw)
        i = int(kw.get("NextToken", "0"))
        page = {"Events": self.pages[i]}
        if i + 1 < len(self.pages):
            page["NextToken"] = str(i + 1)
        return page


class Logs:
    def __init__(self, events=None):
        self.events, self.calls = events or [], []

    def filter_log_events(self, **kw):
        self.calls.append(kw)
        return {"events": self.events}


class Table:
    def __init__(self, items=None, fail=False):
        self.items, self.fail, self.calls = items or [], fail, []

    def scan(self, **kw):
        self.calls.append(kw)
        if self.fail:
            raise RuntimeError("AccessDenied")
        return {"Items": self.items}


def entry(kind: str, ref: str, ms: int, approval_id: str | None = None) -> dict:
    e = {"kind": kind, "ref": ref, "signedAtMs": ms, "sha256": "ab" * 32}
    if approval_id:
        e["approvalId"] = approval_id
    return e


def campaign(*log, **extra) -> dict:
    return {"campaignId": "camp-1", "startApproval": {"approvalId": "appr-start-1", "approvedAtMs": START - 3_600_000},
            "signLog": list(log), **extra}


def start_row(cid: str, ms: int) -> dict:
    return {"campaignId": cid, "startApproval": {"approvalId": "a"}, "signLog": [entry("start", "1", ms, "a")]}


def run(signs, campaigns=(), bundles=(), log_events=(), pages=None):
    ct = CloudTrail(pages if pages is not None else [list(signs)])
    return reconcile.reconcile(cloudtrail=ct, logs=Logs(list(log_events)), campaigns=Table(list(campaigns)),
                               bundles=Table(list(bundles)), key_arn=KEY_ARN, authorization_key_arn=AUTH_KEY_ARN,
                               api_session_arn=SESSION,
                               log_group=LOG_GROUP, start_ms=START, end_ms=END)


def ids(unmatched) -> list[str]:
    return sorted(s["eventId"] for s in unmatched)


# ── each match-list kind matches (signLog source, F4f) ──────────────────────

def test_start_entry_matches():
    assert run([sign_event("e1", T)], campaigns=[start_row("c", T + 2000)]) == []


def test_one_start_entry_backs_one_signature():
    assert ids(run([sign_event("e1", T), sign_event("e2", T + 1000)], campaigns=[start_row("c", T)])) == ["e2"]


def test_wave_ready_entry_matches():
    row = campaign(entry("waveReady", "2", T), **{"WAVE_READY#2": {"writtenAtMs": T - 60_000}})
    assert run([sign_event("e1", T + 3000)], campaigns=[row]) == []


def test_wave_ready_entry_without_wave_ready_attribute_alarms():
    row = campaign(entry("waveReady", "2", T), **{"WAVE_READY#3": {"writtenAtMs": T - 60_000}})
    assert ids(run([sign_event("e1", T)], campaigns=[row])) == ["e1"]


def test_cohort_updated_entry_matches():
    row = campaign(entry("cohortUpdated", "3", T), includeLateJoiners=True)
    assert run([sign_event("e1", T - 4000)], campaigns=[row]) == []


def test_cohort_updated_entry_without_late_joiners_alarms():
    row = campaign(entry("cohortUpdated", "3", T), includeLateJoiners=False)
    assert ids(run([sign_event("e1", T)], campaigns=[row])) == ["e1"]


def test_extension_entry_matches():
    row = campaign(entry("extension", "2", T, "appr-ext-1"),
                   extensionApprovals={"2": {"approvalId": "appr-ext-1", "approvedAtMs": T}})
    assert run([sign_event("e1", T + 500)], campaigns=[row]) == []


def test_extension_entry_with_other_approval_alarms():
    row = campaign(entry("extension", "2", T, "appr-ext-0"),
                   extensionApprovals={"2": {"approvalId": "appr-ext-1", "approvedAtMs": T}})
    assert ids(run([sign_event("e1", T)], campaigns=[row])) == ["e1"]


def test_resume_entry_matches():
    row = campaign(entry("resume", "2", T, "appr-resume-1"),
                   resumeApprovals=[{"approvalId": "appr-resume-1", "waves": [2], "approvedAtMs": T - 100}])
    assert run([sign_event("e1", T)], campaigns=[row]) == []


def test_resume_entry_for_unlisted_wave_alarms():
    row = campaign(entry("resume", "3", T, "appr-resume-1"),
                   resumeApprovals=[{"approvalId": "appr-resume-1", "waves": [2], "approvedAtMs": T - 100}])
    assert ids(run([sign_event("e1", T)], campaigns=[row])) == ["e1"]


def test_start_entry_with_other_approval_alarms():
    row = campaign(entry("start", "1", T, "appr-start-9"))
    assert ids(run([sign_event("e1", T)], campaigns=[row])) == ["e1"]


def test_reissued_wave_keeps_both_entries():
    row = campaign(entry("start", "1", T, "appr-start-1"), entry("cohortUpdated", "1", T + 60_000),
                   includeLateJoiners=True)
    assert run([sign_event("e1", T), sign_event("e2", T + 60_000)], campaigns=[row]) == []


def test_promotion_entries_match_every_header_and_the_manifest():
    log = [entry("promotion", r, T - 300 + 100 * i, "appr-prom-1")
           for i, r in enumerate(("PROD#t1", "PROD#t2", "PROD#manifest"))]
    row = {"bundleId": "b", "version": "1.0-rc", "promotionApproval": {"approvalId": "appr-prom-1"}, "signLog": log}
    signs = [sign_event("h1", T - 300, key=KEY_ARN), sign_event("h2", T - 200, key=KEY_ARN),
             sign_event("m", T - 100, key=KEY_ARN), sign_event("x", T + 20_000, key=KEY_ARN)]
    assert ids(run(signs, bundles=[row])) == ["x"]


def test_promotion_entry_without_its_approval_alarms():
    row = {"bundleId": "b", "version": "1.0-rc", "promotionApproval": {"approvalId": "appr-prom-2"},
           "signLog": [entry("promotion", "PROD#manifest", T, "appr-prom-1")]}
    assert ids(run([sign_event("e1", T, key=KEY_ARN)], bundles=[row])) == ["e1"]


@pytest.mark.parametrize("channel", ["DEV", "QA"])
def test_channel_publish_entries_match(channel):
    row = {"bundleId": "b", "version": "1.0-rc",
           "signLog": [entry("channelPublish", f"{channel}#t1", T), entry("channelPublish", f"{channel}#manifest", T + 50)]}
    assert run([sign_event("h", T, key=KEY_ARN), sign_event("m", T + 50, key=KEY_ARN)], bundles=[row]) == []


def test_channel_publish_entry_for_prod_alarms():
    row = {"bundleId": "b", "version": "1.0", "signLog": [entry("channelPublish", "PROD#manifest", T)]}
    assert ids(run([sign_event("e1", T, key=KEY_ARN)], bundles=[row])) == ["e1"]


def test_campaign_kind_on_a_bundle_row_alarms():
    row = {"bundleId": "b", "version": "1.0", "startApproval": {"approvalId": "a"},
           "signLog": [entry("start", "1", T, "a")]}
    # The release key is the one that reads bundle rows; a campaign kind there backs nothing.
    assert ids(run([sign_event("e1", T, key=KEY_ARN)], bundles=[row])) == ["e1"]


def test_bundle_kind_on_a_campaign_row_alarms():
    row = campaign(entry("channelPublish", "QA#manifest", T))
    assert ids(run([sign_event("e1", T)], campaigns=[row])) == ["e1"]


def test_unknown_kind_alarms():
    row = campaign(entry("bench", "1", T, "appr-start-1"))
    assert ids(run([sign_event("e1", T)], campaigns=[row])) == ["e1"]


def test_stored_approval_without_sign_log_matches_nothing():
    row = {"campaignId": "c", "startApproval": {"approvalId": "a", "approvedAtMs": T}}
    assert ids(run([sign_event("e1", T)], campaigns=[row])) == ["e1"]


def test_sign_unstored_log_line_matches():
    line = json.dumps({"event": "ota_sign_unstored", "sha256": "ab", "kind": "manifest", "signedAtMs": T})
    unmatched = run([sign_event("e1", T + 1000, key=KEY_ARN)], log_events=[{"eventId": "l1", "message": line + "\n"}])
    assert unmatched == []


def test_log_read_covers_bucket_plus_tolerance():
    logs = Logs()
    reconcile.reconcile(cloudtrail=CloudTrail([[]]), logs=logs, campaigns=Table(), bundles=Table(), key_arn=KEY_ARN,
                        authorization_key_arn=AUTH_KEY_ARN, api_session_arn=SESSION, log_group=LOG_GROUP,
                        start_ms=START, end_ms=END)
    assert logs.calls[0]["logGroupName"] == LOG_GROUP
    assert (logs.calls[0]["startTime"], logs.calls[0]["endTime"]) == (START - 10_000, END + 10_000)
    assert "ota_sign_unstored" in logs.calls[0]["filterPattern"]


# ── alarms ──────────────────────────────────────────────────────────────────

def test_wrong_session_alarms_even_with_an_entry(capsys):
    unmatched = run([sign_event("e1", T, principal=OTHER)], campaigns=[start_row("c", T)])
    assert ids(unmatched) == ["e1"]
    lines = [json.loads(x) for x in capsys.readouterr().out.splitlines()]
    alarm = [x for x in lines if x.get("event") == "ota_unmatched_sign"]
    assert alarm == [{"event": "ota_unmatched_sign", "eventId": "e1", "eventTimeMs": T, "principalArn": OTHER,
                      "keyArn": AUTH_KEY_ARN, "reason": "WRONG_SESSION"}]
    emf = [x for x in lines if "_aws" in x]
    assert emf[-1]["UnmatchedSign"] == 1
    assert emf[-1]["_aws"]["CloudWatchMetrics"][0]["Namespace"] == "CMS/Ota"
    assert emf[-1]["_aws"]["CloudWatchMetrics"][0]["Dimensions"] == [[]]


def test_sign_with_no_entry_alarms():
    assert ids(run([sign_event("e1", T)])) == ["e1"]


def test_entry_outside_tolerance_does_not_match():
    assert ids(run([sign_event("e1", T)], campaigns=[start_row("c", T + 10_001)])) == ["e1"]


def test_far_entry_does_not_match():
    assert ids(run([sign_event("e1", T)], campaigns=[start_row("c", T + 120_000)])) == ["e1"]


def test_two_signs_one_entry_one_alarms():
    assert ids(run([sign_event("e1", T + 1000), sign_event("e2", T + 2000)], campaigns=[start_row("c", T)])) == ["e2"]


def test_greedy_nearest_first():
    rows = [start_row("c1", T), start_row("c2", T + 9000)]
    assert run([sign_event("e1", T + 5000), sign_event("e2", T + 9000)], campaigns=rows) == []


def test_other_key_is_ignored():
    other = KEY_ARN.replace("1111aaaa", "9999ffff")
    assert run([sign_event("e1", T, key=other)]) == []


def test_zero_unmatched_still_emits_the_metric(capsys):
    run([])
    emf = [json.loads(x) for x in capsys.readouterr().out.splitlines() if "_aws" in x]
    assert emf[-1]["UnmatchedSign"] == 0


# ── pagination, failure, window ─────────────────────────────────────────────

def test_second_cloudtrail_page_is_read():
    ct_pages = [[sign_event("p1", T)], [sign_event("p2", T + 60_000)]]
    unmatched = run(None, pages=ct_pages)
    assert ids(unmatched) == ["p1", "p2"]


def test_cloudtrail_query_names_sign_and_the_bucket():
    ct = CloudTrail([[]])
    reconcile.read_sign_events(ct, KEY_ARN, START, END)
    kw = ct.calls[0]
    assert kw["LookupAttributes"] == [{"AttributeKey": "EventName", "AttributeValue": "Sign"}]
    assert int(kw["StartTime"].timestamp() * 1000) == START and int(kw["EndTime"].timestamp() * 1000) == END


def test_event_at_bucket_end_belongs_to_next_bucket():
    assert ids(run([sign_event("a", START), sign_event("b", END)])) == ["a"]


def test_table_read_failure_emits_reconcile_failed_and_raises(capsys):
    with pytest.raises(RuntimeError):
        reconcile.reconcile(cloudtrail=CloudTrail([[]]), logs=Logs(), campaigns=Table(fail=True), bundles=Table(),
                            key_arn=KEY_ARN, authorization_key_arn=AUTH_KEY_ARN, api_session_arn=SESSION,
                            log_group=LOG_GROUP,
                            start_ms=START, end_ms=END)
    emf = [json.loads(x) for x in capsys.readouterr().out.splitlines() if "_aws" in x]
    assert emf == [emf[0]] and emf[0]["ReconcileFailed"] == 1


def test_scans_are_projected():
    campaigns, bundles = Table(), Table()
    reconcile.reconcile(cloudtrail=CloudTrail([[]]), logs=Logs(), campaigns=campaigns, bundles=bundles,
                        key_arn=KEY_ARN, authorization_key_arn=AUTH_KEY_ARN, api_session_arn=SESSION,
                            log_group=LOG_GROUP, start_ms=START, end_ms=END)
    for t in (campaigns, bundles):
        assert t.calls[0]["ProjectionExpression"]
        assert set(t.calls[0]["ExpressionAttributeNames"]) == set(t.calls[0]["ProjectionExpression"].split(", "))
        assert "signLog" in t.calls[0]["ExpressionAttributeNames"].values()


def test_consecutive_scheduled_times_tile():
    a = reconcile.bucket_for("2026-12-11T15:45:00Z")
    b = reconcile.bucket_for("2026-12-11T16:00:00Z")
    assert a[1] == b[0] and a[1] - a[0] == b[1] - b[0] == 15 * 60 * 1000
    assert a == (int(datetime(2026, 12, 11, 15, 15, tzinfo=timezone.utc).timestamp() * 1000),
                 int(datetime(2026, 12, 11, 15, 30, tzinfo=timezone.utc).timestamp() * 1000))


def test_late_delivered_schedule_keeps_its_bucket():
    assert reconcile.bucket_for("2026-12-11T15:45:00Z") == reconcile.bucket_for("2026-12-11T15:46:30Z")


def test_missing_time_refuses():
    with pytest.raises(reconcile.ReconcileError):
        reconcile.bucket_for(None)


def test_api_session_arn_form():
    assert reconcile.api_session_arn(KEY_ARN, ROLE, FUNC) == SESSION


# ── two keys (C1.2, issue 2026-12-14-ota-one-key-manifests-and-authorizations) ──

def test_release_key_sign_does_not_match_a_campaign_entry():
    """A manifest signed at the moment a wave was signed (the wave's entry is there) still alarms: campaign-row
    entries back only wave-authorization-key signatures."""
    assert ids(run([sign_event("m", T, key=KEY_ARN)], campaigns=[start_row("c", T)])) == ["m"]


def test_authorization_key_sign_does_not_match_a_bundle_entry():
    row = {"bundleId": "b", "version": "1.0-rc", "signLog": [entry("channelPublish", "QA#manifest", T)]}
    assert ids(run([sign_event("w", T, key=AUTH_KEY_ARN)], bundles=[row])) == ["w"]


def test_each_key_matches_its_own_entries_in_one_bucket():
    bundle = {"bundleId": "b", "version": "1.0-rc", "signLog": [entry("channelPublish", "QA#manifest", T)]}
    signs = [sign_event("w", T), sign_event("m", T + 1, key=KEY_ARN)]
    assert run(signs, campaigns=[start_row("c", T)], bundles=[bundle]) == []


@pytest.mark.parametrize("line_kind, key, matched", [
    ("waveAuthorization", AUTH_KEY_ARN, True), ("waveAuthorization", KEY_ARN, False),
    ("manifest", KEY_ARN, True), ("header", KEY_ARN, True), ("manifest", AUTH_KEY_ARN, False),
    ("somethingNew", KEY_ARN, False), ("somethingNew", AUTH_KEY_ARN, False), (None, KEY_ARN, False)])
def test_unstored_line_backs_only_its_own_key(line_kind, key, matched):
    line = json.dumps({"event": "ota_sign_unstored", "sha256": "ab", "kind": line_kind, "signedAtMs": T})
    unmatched = run([sign_event("e1", T, key=key)], log_events=[{"eventId": "l1", "message": line}])
    assert (unmatched == []) is matched


@pytest.mark.parametrize("auth_key", [KEY_ARN, ""])
def test_one_key_for_both_or_a_missing_key_fails_the_run(auth_key, capsys):
    with pytest.raises(reconcile.ReconcileError):
        reconcile.reconcile(cloudtrail=CloudTrail([[]]), logs=Logs(), campaigns=Table(), bundles=Table(),
                            key_arn=KEY_ARN, authorization_key_arn=auth_key, api_session_arn=SESSION,
                            log_group=LOG_GROUP, start_ms=START, end_ms=END)
    emf = [json.loads(x) for x in capsys.readouterr().out.splitlines() if "_aws" in x]
    assert emf and emf[0]["ReconcileFailed"] == 1


def test_read_sign_events_tags_each_event_with_its_key():
    ct = CloudTrail([[sign_event("w", T), sign_event("m", T, key=KEY_ARN),
                      sign_event("o", T, key=KEY_ARN.replace("1111aaaa", "9999ffff"))]])
    out = reconcile.read_sign_events(ct, [KEY_ARN, AUTH_KEY_ARN], START, END)
    assert {(e["eventId"], e["keyArn"]) for e in out} == {("w", AUTH_KEY_ARN), ("m", KEY_ARN)}
    assert len(ct.calls) == 1, "one CloudTrail query covers both keys (LookupEvents is 2 TPS)"


def test_sign_event_naming_both_keys_fails_the_run(capsys):
    ev = sign_event("both", T, key=KEY_ARN)
    ev["Resources"].append({"ResourceType": "AWS::KMS::Key", "ResourceName": AUTH_KEY_ARN})
    with pytest.raises(reconcile.ReconcileError):
        run([ev])
    emf = [json.loads(x) for x in capsys.readouterr().out.splitlines() if "_aws" in x]
    assert emf and emf[0]["ReconcileFailed"] == 1
