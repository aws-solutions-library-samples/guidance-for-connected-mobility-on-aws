# SPDX-License-Identifier: Apache-2.0
"""``kms:Sign`` reconciliation job (T5.3; D26 W1, D27 W4, D28 match list).

Runs every 15 minutes from an EventBridge schedule under its own role (CloudTrail, Scan and log reads only; no
``kms:Sign``, no MSK, no table write). Each run covers the aligned 15-minute bucket that ends 15 minutes before the
scheduled ``time`` (CloudTrail delivery lag), ``[start, end)``, so consecutive runs tile time with no gap or overlap.

1. Every CloudTrail ``Sign`` event in the bucket on either OTA signing key (all pages, one query): the release key
   (manifests, software headers) and the wave-authorization key (C1.2, two keys).
2. The match list (D28), one entry per signature: each row's ``signLog`` (written by the OTA API in the same
   conditional store as the signature, ``services/ota/signing.py``), plus ``ota_sign_unstored`` lines (F4c) from
   the OTA API log group, the bucket +-10 s. A ``signLog`` entry backs a signature only if the row holds what its
   kind needs (``_backed``): ``start``/``extension``/``resume`` an approval with the entry's ``approvalId``
   (a resume approval must also list the wave); ``waveReady`` a ``WAVE_READY#<ref>`` attribute; ``cohortUpdated``
   ``includeLateJoiners``; ``channelPublish`` a DEV or QA ref; ``promotion`` a ``promotionApproval`` with the
   entry's ``approvalId``. Campaign kinds count only on campaign rows, bundle kinds only on bundle rows; an
   unbacked entry backs nothing (its signature alarms). Rows are read by a projected Scan of the campaigns and
   bundles tables: fine at v1a scale, replace with an index or a stream before fleet scale.
3. A signature is matched only if its session is the OTA API Lambda's own role session and one not-yet-matched
   entry lies within +-10 s of ``eventTime`` (greedy, one-to-one, nearest first). Matching is per key: a release-key
   signature matches only bundle-row entries and unstored ``manifest``/``header`` lines, an authorization-key
   signature only campaign-row entries and unstored ``waveAuthorization`` lines. So a release-key signature made
   while a wave was being signed (a manifest signed under cover of a wave authorization) alarms.
4. Every unmatched signature logs one ``ota_unmatched_sign`` line and counts in EMF ``CMS/Ota UnmatchedSign``; a run
   that cannot read CloudTrail, a table or the log group emits ``ReconcileFailed`` and raises.

CloudTrail ``Sign`` events carry no message or digest, so this matches by session and time, not content. The real
event shape needs the T5.6 live check before the alarm is trusted. Scope (D27 W4): this catches a signer outside the
OTA API, not a misused OTA API, which writes the rows it is matched against.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from decimal import Decimal


BUCKET_MS = 15 * 60 * 1000
LAG_MS = 15 * 60 * 1000
TOLERANCE_MS = 10_000
# A projection cannot name attributes it has not read, so WAVE_READY#2..#100 are listed explicitly; a waveReady
# entry for a later wave is unbacked (alarms).
MAX_PROJECTED_WAVES = 100
METRIC_NAMESPACE = "CMS/Ota"
UNSTORED_FILTER = '{ $.event = "ota_sign_unstored" }'

CAMPAIGN_ATTRIBUTES = ("campaignId", "startApproval", "extensionApprovals", "resumeApprovals", "includeLateJoiners",
                       "signLog")
BUNDLE_ATTRIBUTES = ("bundleId", "version", "promotionApproval", "signLog")
CAMPAIGN_KINDS = frozenset({"start", "waveReady", "cohortUpdated", "extension", "resume"})   # authorization key
BUNDLE_KINDS = frozenset({"channelPublish", "promotion"})                                   # release key
# ota_sign_unstored ``kind`` values per key (signing.py, transitions.py); an unknown kind backs neither key.
AUTHORIZATION_UNSTORED_KINDS = frozenset({"waveAuthorization"})
RELEASE_UNSTORED_KINDS = frozenset({"manifest", "header"})
RC_CHANNELS = frozenset({"DEV", "QA"})


class ReconcileError(RuntimeError):
    """A required read failed; the run is not trusted."""


# ── window ──────────────────────────────────────────────────────────────────

def bucket_for(scheduled_time: str) -> tuple[int, int]:
    """``[start, end)`` in epoch ms for the scheduled event ``time`` (ISO 8601, e.g. ``2026-12-11T15:45:00Z``)."""
    if not isinstance(scheduled_time, str) or not scheduled_time:
        raise ReconcileError("scheduled event has no time")
    try:
        t = datetime.fromisoformat(scheduled_time.replace("Z", "+00:00"))
    except ValueError:
        raise ReconcileError(f"scheduled event time {scheduled_time!r} is not ISO 8601") from None
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    ms = int(t.timestamp() * 1000)
    end = (ms // BUCKET_MS) * BUCKET_MS - LAG_MS
    return end - BUCKET_MS, end


# ── reads ───────────────────────────────────────────────────────────────────

def read_sign_events(cloudtrail, key_arns, start_ms: int, end_ms: int) -> list[dict]:
    """``[{eventId, timeMs, principal, keyArn}]`` for every ``Sign`` on one of *key_arns* (a key ARN or a list of
    them) with ``start <= eventTime < end``; ``keyArn`` is the listed ARN the event names. One CloudTrail query."""
    arns = [key_arns] if isinstance(key_arns, str) else list(key_arns)
    by_ref = {}
    for arn in arns:
        by_ref[arn] = arn
        by_ref[arn.rsplit("/", 1)[-1]] = arn
    kwargs = {"LookupAttributes": [{"AttributeKey": "EventName", "AttributeValue": "Sign"}],
              "StartTime": datetime.fromtimestamp(start_ms / 1000, timezone.utc),
              "EndTime": datetime.fromtimestamp(end_ms / 1000, timezone.utc)}
    out = []
    while True:
        page = cloudtrail.lookup_events(**kwargs)
        for ev in page.get("Events", []):
            detail = json.loads(ev.get("CloudTrailEvent") or "{}")
            names = {r.get("ResourceName") for r in ev.get("Resources") or []}
            key_param = (detail.get("requestParameters") or {}).get("keyId")
            hits = {a for a in arns if a in names} | ({by_ref[key_param]} if key_param in by_ref else set())
            if len(hits) != 1:   # no listed key, or an event naming both (never seen): not ours / ambiguous
                if len(hits) > 1:
                    raise ReconcileError(f"Sign event {ev.get('EventId')} names more than one OTA key")
                continue
            time_ms = _event_time_ms(detail.get("eventTime"), ev.get("EventTime"))
            if not start_ms <= time_ms < end_ms:
                continue
            out.append({"eventId": ev.get("EventId") or detail.get("eventID"), "timeMs": time_ms,
                        "principal": (detail.get("userIdentity") or {}).get("arn"), "keyArn": hits.pop()})
        token = page.get("NextToken")
        if not token:
            return out
        kwargs["NextToken"] = token


def campaign_entries(table) -> list[dict]:
    names = {f"#a{i}": a for i, a in enumerate(CAMPAIGN_ATTRIBUTES)}
    names.update({f"#w{n}": f"WAVE_READY#{n}" for n in range(2, MAX_PROJECTED_WAVES + 1)})
    entries = []
    for row in _scan(table, names):
        entries.extend(_sign_log_entries(row, CAMPAIGN_KINDS, str(row.get("campaignId"))))
    return entries


def bundle_entries(table) -> list[dict]:
    names = {f"#a{i}": a for i, a in enumerate(BUNDLE_ATTRIBUTES)}
    entries = []
    for row in _scan(table, names):
        entries.extend(_sign_log_entries(row, BUNDLE_KINDS, f"{row.get('bundleId')}#{row.get('version')}"))
    return entries


def unstored_entries(logs, log_group: str, start_ms: int, end_ms: int) -> list[dict]:
    """One entry per ``ota_sign_unstored`` line logged in the bucket +-10 s."""
    kwargs = {"logGroupName": log_group, "filterPattern": UNSTORED_FILTER,
              "startTime": start_ms - TOLERANCE_MS, "endTime": end_ms + TOLERANCE_MS}
    entries = []
    while True:
        page = logs.filter_log_events(**kwargs)
        for ev in page.get("events", []):
            msg = ev.get("message") or ""
            try:
                line = json.loads(msg[msg.index("{"):])
            except ValueError:
                continue
            t = _int(line.get("signedAtMs"))
            if line.get("event") == "ota_sign_unstored" and t is not None:
                entries.append({"kind": "unstored", "ref": ev.get("eventId") or line.get("sha256"), "timeMs": t,
                                "unstoredKind": line.get("kind")})
        token = page.get("nextToken")
        if not token:
            return entries
        kwargs["nextToken"] = token


# ── matching ────────────────────────────────────────────────────────────────

def match(signs: list[dict], entries: list[dict], api_session_arn: str) -> list[dict]:
    """The unmatched signatures: wrong session, or no free entry within +-10 s (greedy, one-to-one, nearest first)."""
    candidates = [s for s in signs if s.get("principal") == api_session_arn]
    pairs = sorted(((abs(s["timeMs"] - e["timeMs"]), si, ei)
                    for si, s in enumerate(candidates) for ei, e in enumerate(entries)
                    if abs(s["timeMs"] - e["timeMs"]) <= TOLERANCE_MS))
    used_s, used_e = set(), set()
    for _, si, ei in pairs:
        if si in used_s or ei in used_e:
            continue
        used_s.add(si)
        used_e.add(ei)
    unmatched = [s for s in signs if s.get("principal") != api_session_arn]
    unmatched += [s for si, s in enumerate(candidates) if si not in used_s]
    return unmatched


def reconcile(*, cloudtrail, logs, campaigns, bundles, key_arn: str, authorization_key_arn: str,
              api_session_arn: str, log_group: str, start_ms: int, end_ms: int) -> list[dict]:
    """Run one bucket; returns the unmatched signatures (already logged and counted). *key_arn* is the release key,
    *authorization_key_arn* the wave-authorization key; each key's signatures match only that key's entries."""
    try:
        if not key_arn or not authorization_key_arn or key_arn == authorization_key_arn:
            raise ReconcileError("the release key and the wave-authorization key must be two different key ARNs")
        signs = read_sign_events(cloudtrail, [key_arn, authorization_key_arn], start_ms, end_ms)
        unstored = unstored_entries(logs, log_group, start_ms, end_ms)
        by_key = {
            key_arn: bundle_entries(bundles)
            + [e for e in unstored if e.get("unstoredKind") in RELEASE_UNSTORED_KINDS],
            authorization_key_arn: campaign_entries(campaigns)
            + [e for e in unstored if e.get("unstoredKind") in AUTHORIZATION_UNSTORED_KINDS],
        }
    except Exception:
        _emf("ReconcileFailed", 1)
        raise
    lo, hi = start_ms - TOLERANCE_MS, end_ms + TOLERANCE_MS
    unmatched = []
    for arn, entries in by_key.items():
        entries = [e for e in entries if lo <= e["timeMs"] < hi]
        unmatched += match([s for s in signs if s["keyArn"] == arn], entries, api_session_arn)
    unmatched.sort(key=lambda s: (s["timeMs"], str(s.get("eventId"))))
    for s in unmatched:
        print(json.dumps({"event": "ota_unmatched_sign", "eventId": s.get("eventId"), "eventTimeMs": s["timeMs"],
                          "principalArn": s.get("principal"), "keyArn": s.get("keyArn"),
                          "reason": "WRONG_SESSION" if s.get("principal") != api_session_arn else "NO_MATCH"},
                         sort_keys=True))
    _emf("UnmatchedSign", len(unmatched))
    return unmatched


def api_session_arn(key_arn: str, role_name: str, function_name: str) -> str:
    """``arn:<partition>:sts::<account>:assumed-role/<role>/<function>`` (the Lambda's own session)."""
    parts = key_arn.split(":")
    if len(parts) < 6 or not parts[4] or not role_name or not function_name:
        raise ReconcileError("signing key ARN, API role name and API function name are required")
    return f"arn:{parts[1]}:sts::{parts[4]}:assumed-role/{role_name}/{function_name}"


def handler(event, context):
    """EventBridge scheduled event -> one bucket. Configuration from the environment (set by the CDK stack)."""
    import boto3
    try:
        key_arn = os.environ["OTA_SIGNING_KEY_ARN"]
        authorization_key_arn = os.environ["OTA_AUTHORIZATION_KEY_ARN"]
        session = api_session_arn(key_arn, os.environ["OTA_API_ROLE_NAME"], os.environ["OTA_API_FUNCTION_NAME"])
        start, end = bucket_for((event or {}).get("time"))
        ddb = boto3.resource("dynamodb")
        clients = {"cloudtrail": boto3.client("cloudtrail"), "logs": boto3.client("logs"),
                   "campaigns": ddb.Table(os.environ["OTA_CAMPAIGNS_TABLE"]),
                   "bundles": ddb.Table(os.environ["OTA_BUNDLES_TABLE"])}
        log_group = os.environ["OTA_API_LOG_GROUP"]
    except Exception:
        _emf("ReconcileFailed", 1)
        raise
    unmatched = reconcile(**clients, key_arn=key_arn, authorization_key_arn=authorization_key_arn,
                          api_session_arn=session, log_group=log_group,
                          start_ms=start, end_ms=end)
    return {"startMs": start, "endMs": end, "unmatched": len(unmatched)}


# ── internals ───────────────────────────────────────────────────────────────

def _scan(table, names: dict) -> list[dict]:
    kwargs = {"ProjectionExpression": ", ".join(names), "ExpressionAttributeNames": names}
    rows = []
    while True:
        page = table.scan(**kwargs)
        rows.extend(page.get("Items", []))
        last = page.get("LastEvaluatedKey")
        if not last:
            return rows
        kwargs["ExclusiveStartKey"] = last


def _sign_log_entries(row: dict, kinds: frozenset, row_ref: str) -> list[dict]:
    """One match entry per backed ``signLog`` entry of *row*; malformed or unbacked entries back nothing."""
    out = []
    for e in row.get("signLog") or []:
        if not isinstance(e, dict) or e.get("kind") not in kinds:
            continue
        t = _int(e.get("signedAtMs"))
        if t is not None and _backed(row, e):
            out.append({"kind": e["kind"], "ref": f"{row_ref}#{e.get('ref')}", "timeMs": t})
    return out


def _backed(row: dict, e: dict) -> bool:
    """Whether *row* holds what entry *e*'s kind needs (D28 match list)."""
    kind, ref, approval_id = e.get("kind"), e.get("ref"), e.get("approvalId")
    if kind in ("start", "extension", "resume", "promotion") and (not isinstance(approval_id, str) or not approval_id):
        return False
    if kind == "start":
        return _approval_id(row.get("startApproval")) == approval_id
    if kind == "extension":
        ext = row.get("extensionApprovals")
        return isinstance(ext, dict) and any(_approval_id(a) == approval_id for a in ext.values())
    if kind == "resume":
        wave = _int(ref)
        return wave is not None and any(
            _approval_id(a) == approval_id and wave in [_int(x) for x in a.get("waves") or []]
            for a in row.get("resumeApprovals") or [] if isinstance(a, dict))
    if kind == "waveReady":
        return isinstance(ref, str) and isinstance(row.get(f"WAVE_READY#{ref}"), dict)
    if kind == "cohortUpdated":
        return row.get("includeLateJoiners") is True
    if kind == "channelPublish":
        return isinstance(ref, str) and ref.split("#", 1)[0] in RC_CHANNELS
    if kind == "promotion":
        return _approval_id(row.get("promotionApproval")) == approval_id
    return False


def _approval_id(approval):
    return approval.get("approvalId") if isinstance(approval, dict) else None


def _event_time_ms(iso, fallback) -> int:
    if isinstance(iso, str):
        return int(datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp() * 1000)
    if isinstance(fallback, datetime):
        return int(fallback.timestamp() * 1000)
    raise ReconcileError("Sign event has no eventTime")


def _int(v):
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, Decimal) and v == v.to_integral_value():
        return int(v)
    if isinstance(v, str) and v.isdigit():
        return int(v)
    return None


def _emf(metric: str, value: int) -> None:
    print(json.dumps({"_aws": {"Timestamp": int(datetime.now(timezone.utc).timestamp() * 1000),
                               "CloudWatchMetrics": [{"Namespace": METRIC_NAMESPACE, "Dimensions": [[]],
                                                      "Metrics": [{"Name": metric, "Unit": "Count"}]}]},
                      metric: value}))
