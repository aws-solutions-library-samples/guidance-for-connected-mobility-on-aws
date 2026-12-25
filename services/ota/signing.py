# SPDX-License-Identifier: Apache-2.0
"""Manifest and wave-authorization signing (D26 C1.1/C1.2, D27 W1, D28, D29).

Every signing trigger (wave open, late-joiner re-issue, window extension, resume) follows one order:
    1. consistent read of the campaign row; refuse if the campaign or the wave is HALTED or CANCELLED
    2. sign the WaveAuthorization
    3. store it with a conditional write (``status = RUNNING`` and the wave not halted)
    4. publish ``WaveOpened`` to ``ota-control`` only after the store succeeded
A halt that lands between 1 and 3 makes the store fail, so nothing is published.

Wave open trusts only the campaign row: a ``WaveReady`` record is a wake-up and its content is
ignored. ``WAVE_READY#<n>`` evidence must pass the campaign thresholds, the watch window must
have ended, and the terminal/failed counts in ``ota-vehicle-status`` must agree (D29).

Encoding (spec D30): the signer's input is ``meridian.ota.v1.WaveAuthorization.SerializeToString()``
built from ``services/ota/ota_pb2.py`` (bytes fields raw, times ``not_before_ms``/``not_after_ms``
in epoch ms). Those exact bytes are stored and sent; nothing re-serializes a parsed message.

Stored authorization (campaign row ``authorizations[str(wave)]``), returned by every trigger:
    {"wave": n, "authorizationBytes": <signed bytes>, "signatureDer": <signer output>,
     "firstNotBeforeMs": <not_before_ms of the wave's first authorization, for the D28 cap>}
Published ``WaveOpened``:
    {"type": "WaveOpened", "campaignId": id, "wave": n,
     "signedAuthorization": base64(SignedWaveAuthorization(authorization_bytes, signature_der)
                                   .SerializeToString())}
``approval_id`` is the row's ``startApproval.approvalId`` for wave open and late-joiner re-issue, the
extension approval's id for an extension, and the resume approval's id on resume.

Sign ledger (D28 match list, F4f): every ``signer.sign`` appends one entry to the row's list ``signLog`` in the
same conditional store that stores the signature (campaign row for wave authorizations, bundle row for channel
publish and promotion): ``{kind, ref, signedAtMs, sha256, approvalId?}``. ``signedAtMs`` is the clock read
immediately before ``sign``; ``sha256`` is the hex digest of the signed message; ``approvalId`` is present when the
path has its own approval (start, extension, resume, promotion). A refused store appends nothing and logs
``ota_sign_unstored`` instead. A store that would take ``signLog`` past ``SIGN_LOG_MAX`` entries is refused before
signing (``SIGN_LOG_FULL``): fine at v1a scale; replace the list with a ledger table before fleet scale.
"""
from __future__ import annotations

import base64
import hashlib
import json
import uuid
from decimal import ROUND_HALF_EVEN, Decimal, InvalidOperation

from botocore.exceptions import ClientError

from services.ota import cohort, merkle, ota_pb2
from services.ota.approvals import (ELIGIBLE_APPROVER_GROUPS, Actor, OtaRefused, campaign_content_hash,
                                    approval_marks, check_approval, check_ascii_id, make_request, require_group,
                                    require_user_token)
from services.ota.deps import OtaDeps

TERMINAL_STATES = frozenset({"INSTALLED", "FAILED", "ROLLED_BACK"})
FAILED_STATES = frozenset({"FAILED", "ROLLED_BACK"})
MAX_WAVE_WINDOW_MS = 7 * 24 * 3600 * 1000        # D27: notAfter <= notBefore + 7 days
MAX_EXTENDED_WINDOW_MS = 14 * 24 * 3600 * 1000   # D28: extensions capped at 14 days from first notBefore
SIGN_LOG_MAX = 1000                              # F4f: signLog entries per row (replace with a table at fleet scale)
# Which key signs each signLog kind (C1.2, two keys): wave authorizations with the authorization key, bundle
# manifests and software headers with the release key. reconcile.py's CAMPAIGN_KINDS / BUNDLE_KINDS match these.
AUTHORIZATION_KINDS = frozenset({"start", "waveReady", "cohortUpdated", "extension", "resume"})
RELEASE_KINDS = frozenset({"channelPublish", "promotion"})
SIGN_LOG_KINDS = AUTHORIZATION_KINDS | RELEASE_KINDS


class SigningRefused(OtaRefused):
    """Codes: ``NO_READY_EVIDENCE``, ``EVIDENCE_FAILS_THRESHOLDS``, ``WATCH_WINDOW_OPEN``,
    ``EVIDENCE_MISMATCH``, ``HALTED``, ``CANCELLED``, ``NOT_RUNNING``, ``STORE_CONDITION_FAILED``,
    ``EXTENSION_CAP``, ``SIGN_LOG_FULL``, ``WAVE_INCOMPLETE``, ``ASSIGNMENT_MISMATCH``, ``NO_AUTHORIZATION_KEY``,
    ``ONE_KEY_FOR_BOTH``."""


def serialize_authorization(auth: ota_pb2.WaveAuthorization) -> bytes:
    """The bytes the KMS key signs and the car verifies before parsing (D30)."""
    return auth.SerializeToString()


def build_wave_authorization(campaign: dict, wave: int, vin_merkle_root: str, approval_id: str,
                             not_before_ms: int, not_after_ms: int,
                             issued_at_ms: int,
                             max_window_ms: int = MAX_WAVE_WINDOW_MS) -> ota_pb2.WaveAuthorization:
    """Return the ``WaveAuthorization`` message (D27 W1, D30) from the campaign row.

    ``campaign_id``/``model`` from the row, ``manifest_sha256`` = bytes.fromhex(row manifestSha256),
    ``channel`` = ``CHANNEL_<row channel>``, ``vin_merkle_root`` = bytes.fromhex(*vin_merkle_root*).
    Raises SigningRefused if ``not_after_ms - not_before_ms > max_window_ms`` (7 days; an approved
    extension passes MAX_EXTENDED_WINDOW_MS, D28)."""
    if not isinstance(not_before_ms, int) or not isinstance(not_after_ms, int) or not isinstance(issued_at_ms, int):
        raise SigningRefused("INVALID_WINDOW", "window times must be integer epoch ms")
    if max_window_ms not in (MAX_WAVE_WINDOW_MS, MAX_EXTENDED_WINDOW_MS):
        raise SigningRefused("INVALID_WINDOW", "window cap must be 7 or 14 days")
    if not_after_ms <= not_before_ms or not_after_ms - not_before_ms > max_window_ms:
        raise SigningRefused("INVALID_WINDOW", "notAfter must be after notBefore and within the window cap")
    channel = campaign.get("channel")
    if channel not in ("DEV", "QA", "PROD"):
        raise SigningRefused("INVALID_CHANNEL", f"campaign channel {channel!r} is not DEV/QA/PROD")
    manifest = bytes.fromhex(campaign["manifestSha256"])
    root = bytes.fromhex(vin_merkle_root)
    if len(manifest) != 32 or len(root) != 32:
        raise SigningRefused("INVALID_DIGEST", "manifest digest and VIN root must be 32 bytes")
    return ota_pb2.WaveAuthorization(
        campaign_id=campaign["campaignId"], wave=wave, manifest_sha256=manifest, model=campaign["model"],
        channel=ota_pb2.Channel.Value(f"CHANNEL_{channel}"), vin_merkle_root=root,
        not_before_ms=not_before_ms, not_after_ms=not_after_ms, approval_id=approval_id,
        issued_at_ms=issued_at_ms)


def count_wave_status(deps: OtaDeps, campaign_id: str, wave: int, members: frozenset) -> dict:
    """Return ``{"terminal": n, "failed": m}`` for the wave from ota-vehicle-status (all pages), counting only rows
    whose ``vin`` is in *members* (the wave's signed VINs, review G5 security cycle 1: a car outside the wave must
    not dilute the failure rate or make up the terminal count). Rows of the wave for other VINs are ignored; when
    there are any, their number is returned as ``"nonMembers"``."""
    if not isinstance(members, (set, frozenset)):
        raise SigningRefused("ASSIGNMENT_MISMATCH", "wave members must be a set of VINs")
    terminal = failed = non_members = 0
    kwargs = {"IndexName": VEHICLE_STATUS_CAMPAIGN_INDEX, "KeyConditionExpression": "#c = :c",
              "ExpressionAttributeNames": {"#c": "campaignId"}, "ExpressionAttributeValues": {":c": campaign_id}}
    while True:
        page = deps.vehicle_status.query(**kwargs)
        for item in page.get("Items", []):
            if _as_int(item.get("wave")) != wave:
                continue
            if item.get("vin") not in members:
                non_members += 1
                continue
            state = item.get("state")
            if state in TERMINAL_STATES:
                terminal += 1
            if state in FAILED_STATES:
                failed += 1
        last = page.get("LastEvaluatedKey")
        if not last:
            counts = {"terminal": terminal, "failed": failed}
            if non_members:
                counts["nonMembers"] = non_members
            return counts
        kwargs["ExclusiveStartKey"] = last


def check_wave_ready(campaign: dict, wave: int, counts: dict, now_ms: int, wave_size: int) -> None:
    """Raise SigningRefused unless ``WAVE_READY#<wave>`` passes (D28 W1, D29).

    *wave* is the wave being opened; the evidence and *counts* describe wave ``wave - 1``, whose signed VIN count
    is *wave_size*. Checks, in order: the row attribute exists and parses; the campaign thresholds; the watch
    window ended before *now_ms* and the attribute was written after it ended; *counts* (from ota-vehicle-status,
    members only) agree; then ``WAVE_INCOMPLETE`` unless every car of the wave is terminal, in both *counts* and
    the evidence ``terminalCount`` (review G5 security cycle 1, user call: a silent car blocks the next wave).
    ``minTerminal`` stays an extra lower bound."""
    ev = campaign.get(f"WAVE_READY#{wave}")
    th = campaign.get("thresholds")
    if not isinstance(ev, dict):
        raise SigningRefused("NO_READY_EVIDENCE", f"campaign row has no WAVE_READY#{wave}")
    try:
        terminal = _as_int(ev["terminalCount"], strict=True)
        rate = Decimal(str(ev["failureRate"]))
        critical = _as_int(ev["criticalEventCount"], strict=True)
        watch_end = _as_int(ev["watchWindowEndMs"], strict=True)
        written = _as_int(ev["writtenAtMs"], strict=True)
    except (KeyError, TypeError, ValueError, InvalidOperation):
        raise SigningRefused("NO_READY_EVIDENCE", f"WAVE_READY#{wave} is malformed") from None
    if not rate.is_finite():
        raise SigningRefused("NO_READY_EVIDENCE", f"WAVE_READY#{wave} failure rate is not a number")
    try:
        max_rate = Decimal(str(th["maxFailureRate"]))
        max_critical = _as_int(th["maxCriticalEvents"], strict=True)
        min_terminal = _as_int(th["minTerminal"], strict=True)
    except (KeyError, TypeError, ValueError, InvalidOperation):
        raise SigningRefused("EVIDENCE_FAILS_THRESHOLDS", "campaign thresholds are missing or malformed") from None
    if (terminal <= 0 or terminal < min_terminal or rate < 0 or rate > max_rate
            or critical < 0 or critical > max_critical):
        raise SigningRefused("EVIDENCE_FAILS_THRESHOLDS", f"WAVE_READY#{wave} does not pass the campaign thresholds")
    if watch_end > now_ms or written < watch_end:
        raise SigningRefused("WATCH_WINDOW_OPEN", f"watch window for WAVE_READY#{wave} has not ended")
    t_count, f_count = _as_int(counts.get("terminal"), strict=True), _as_int(counts.get("failed"), strict=True)
    table_rate = Decimal(f_count) / Decimal(t_count) if t_count > 0 else None
    if (t_count != terminal or table_rate is None
            or ("failedCount" in ev and _as_int(ev["failedCount"]) != f_count)
            or table_rate.quantize(rate, rounding=ROUND_HALF_EVEN) != rate):
        raise SigningRefused("EVIDENCE_MISMATCH", "ota-vehicle-status counts disagree with WAVE_READY evidence")
    if table_rate > max_rate:
        raise SigningRefused("EVIDENCE_FAILS_THRESHOLDS", "ota-vehicle-status failure rate exceeds the threshold")
    size = _as_int(wave_size)
    if size is None or size < 1 or t_count != size or terminal != size:
        raise SigningRefused("WAVE_INCOMPLETE", f"not every car of wave {wave - 1} is terminal")


def on_wave_ready(deps: OtaDeps, record: dict) -> dict:
    """``WaveReady`` consumer: sign and open wave ``record['wave']`` of ``record['campaignId']``.
    Only those two fields of *record* are used. Returns the stored authorization. A wave that already
    has one is republished from the stored bytes and nothing is signed (a lost ``WaveOpened`` is
    repaired by the repeated wake-up)."""
    return open_wave(deps, record)[0]


def open_wave(deps: OtaDeps, record: dict) -> tuple[dict, bool]:
    """``on_wave_ready`` returning ``(stored authorization, signed)``; ``signed`` is False on a republish."""
    campaign_id = check_ascii_id(record.get("campaignId"), "campaignId")
    wave = _wave_number(record.get("wave"))
    if wave < 2:
        raise SigningRefused("INVALID_WAVE", f"wave {wave} cannot be opened by WaveReady")
    return ensure_wave_authorization(deps, campaign_id, wave)


def ensure_wave_authorization(deps: OtaDeps, campaign_id: str, wave: int, *,
                              resume_approval_id: str | None = None) -> tuple[dict, bool]:
    """The one "ensure and republish" path every retry goes through (review G5 cycle 1, D30).

    Refuses a halted or cancelled campaign or wave, or a campaign that is not RUNNING, before anything is
    signed or published. Then:
    * the wave has a current stored authorization: republish ``WaveOpened`` from the stored bytes, sign nothing;
    * otherwise: sign, conditional-store, publish (wave 1 from the start approval and the approved
      ``startRequest.waveRoots['1']``; a later wave from its ``WAVE_READY`` evidence).
    With *resume_approval_id* (a resumed wave), "current" means issued after the wave's latest HOLD; an older
    one is replaced through ``sign_on_resume``. Returns ``(stored authorization, signed)``."""
    campaign_id = check_ascii_id(campaign_id, "campaignId")
    wave = _wave_number(wave)
    row = _read_campaign(deps, campaign_id)
    _refuse_halted(row, wave)
    if wave > len(row.get("waves") or []):
        raise SigningRefused("INVALID_WAVE", f"campaign has no wave {wave}")
    stored = (row.get("authorizations") or {}).get(str(wave))
    if resume_approval_id is not None:
        if not isinstance(stored, dict):
            raise SigningRefused("INVALID_WAVE", f"wave {wave} was never opened")   # on_wave_ready opens it
        if _parse(stored).issued_at_ms > _wave_hold(row, wave):
            _publish_opened(deps, campaign_id, wave, stored)
            return stored, False
        return sign_on_resume(deps, campaign_id, wave, resume_approval_id), True
    if isinstance(stored, dict):
        _publish_opened(deps, campaign_id, wave, stored)
        return stored, False
    return _open_new_wave(deps, row, wave), True


def _open_new_wave(deps: OtaDeps, row: dict, wave: int) -> dict:
    campaign_id = row["campaignId"]
    auths = row.get("authorizations") or {}
    current = deps.assignments.vins(campaign_id, wave)
    # Every wave is signed only over the assignment the start was approved over (review G5 cycle 2 W2, cycle 3
    # W1): a wave can open days after the approval, so re-compare here. Late joiners are appended to wave N only
    # after it has an authorization, so no append precedes this compare: the assignment has no tail.
    check_approved_assignment(row, wave, current, resolved_minus_remainder=frozenset())
    root = _root(current)
    now = deps.now_ms()
    if wave != 1:
        if str(wave - 1) not in auths:
            raise SigningRefused("INVALID_WAVE", f"wave {wave - 1} has not been opened")
        members = _signed_members(deps, row, wave - 1)
        counts = count_wave_status(deps, campaign_id, wave - 1, members)
        check_wave_ready(row, wave, counts, now, len(members))
    msg = build_wave_authorization(row, wave, root, _start_approval_id(row), now, now + MAX_WAVE_WINDOW_MS, now)
    return _sign_store_publish(deps, row, wave, msg, first_not_before_ms=now, prev=None,
                               kind="start" if wave == 1 else "waveReady", signed_vin_count=len(current))


def _signed_members(deps: OtaDeps, row: dict, wave: int) -> frozenset:
    """The VINs of *wave*'s stored signed ``vin_merkle_root`` (review G5 security cycle 1): with ``m`` the stored
    ``signedVinCount``, ``prev[:m]`` of the wave's assignment. Refuses ASSIGNMENT_MISMATCH unless ``m`` is an int
    with ``1 <= m <= len(prev)`` and ``merkle_root(prev[:m])`` is the stored root."""
    stored = _stored(row, wave)
    prev = deps.assignments.vins(row["campaignId"], wave)
    m = _as_int(stored.get("signedVinCount"))   # DynamoDB returns Decimal
    if not isinstance(prev, list) or m is None or not 1 <= m <= len(prev):
        raise SigningRefused("ASSIGNMENT_MISMATCH", f"wave {wave} authorization has no valid signedVinCount")
    if bytes.fromhex(_root(prev[:m])) != _parse(stored).vin_merkle_root:
        raise SigningRefused("ASSIGNMENT_MISMATCH", f"wave {wave} assignment is not the one last signed")
    return frozenset(prev[:m])


REMAINDER_MISMATCH = "REMAINDER_MISMATCH"


def resolved_minus_remainder(deps: OtaDeps, row: dict) -> frozenset:
    """The VINs a wave N tail may hold (review G5 cycle 4 W1): the cohort as the registry resolves it now, minus the
    start-time remainder. The one registry read behind the late-joiner job, extension and resume of wave N.
    Refuses NO_COHORT_SOURCE, INVALID_COHORT, or REMAINDER_MISMATCH unless ``remainder.json`` exists and its root
    equals the approved ``startRequest.remainderRoot``."""
    if deps.cohort_source is None:
        raise OtaRefused("NO_COHORT_SOURCE", "no vehicle registry configured")
    cohort_ = row.get("cohort")
    if not isinstance(cohort_, dict) or not isinstance(cohort_.get("model"), str) or not cohort_["model"]:
        raise OtaRefused("INVALID_COHORT", "cohort needs a model")
    remainder = set(cohort.check_remainder(deps, row["campaignId"],
                                           (row.get("startRequest") or {}).get("remainderRoot"),
                                           code=REMAINDER_MISMATCH))
    return frozenset(v for v in deps.cohort_source.vins(cohort_) if isinstance(v, str) and v and v not in remainder)


def wave_n_tail(deps: OtaDeps, row: dict, wave: int) -> tuple[frozenset | None, frozenset | None]:
    """``(resolved_minus_remainder, earlier_vins)`` for a re-sign of *wave*: both None for a wave before the last.
    For wave N: the eligible tail VINs (none without late joiners, so the registry is not read) and the VINs of
    waves 1..N-1 as stored."""
    if wave != last_wave(row):
        return None, None
    eligible = resolved_minus_remainder(deps, row) if row.get("includeLateJoiners") is True else frozenset()
    earlier: set[str] = set()
    for n in range(1, wave):
        earlier.update(deps.assignments.vins(row["campaignId"], n))
    return eligible, frozenset(earlier)


def check_approved_assignment(row: dict, wave: int, current, resolved_minus_remainder=None,
                              earlier_vins=None) -> None:
    """Refuse ``ASSIGNMENT_MISMATCH`` unless *current* (wave *wave*'s assignment list as read) is the one the start
    was approved over (review G5 cycle 3 W1). Every sign path calls it before any sign or write.

    With ``count_k = startRequest.waveCounts[k]``: ``merkle_root(current[:count_k]) == startRequest.waveRoots[k]``;
    for a wave before the last, ``len(current) == count_k``. Only wave N (the last) carries a tail, the late
    joiners appended after it opened. With *resolved_minus_remainder* (the late-joiner job, extension and resume
    pass ``resolved_minus_remainder(deps, row)``; wave open passes an empty set, as no append precedes it), let
    ``m`` be the stored authorization's ``signedVinCount`` (``count_N`` when the wave has none yet): the prefix
    ``current[:m]`` must hash to the stored signed ``vin_merkle_root`` with ``count_N <= m <= len(current)``
    (review G5 cycle 5 W1: VINs already signed were checked when signed, and re-signing them grants nothing), and
    every VIN past ``m`` must be in *resolved_minus_remainder*. The whole tail past ``count_N`` must not repeat a
    VIN of the prefix or of the tail, and must not be in
    *earlier_vins* (the VINs of waves 1..N-1, review G5 cycle 4 Suggestion 1; required for a non-empty tail of a
    wave after the first). A row started before ``waveCounts`` existed has none and is refused."""
    req = row.get("startRequest") if isinstance(row.get("startRequest"), dict) else {}
    roots, counts = req.get("waveRoots"), req.get("waveCounts")
    if not isinstance(roots, dict) or not isinstance(counts, dict):
        raise SigningRefused("ASSIGNMENT_MISMATCH", "the start request carries no approved wave roots and counts")
    approved = roots.get(str(wave))
    count = _as_int(counts.get(str(wave)))
    if not isinstance(approved, str) or count is None or count < 1:
        raise SigningRefused("ASSIGNMENT_MISMATCH", f"wave {wave} has no approved root and count")
    if not isinstance(current, list) or len(current) < count:
        raise SigningRefused("ASSIGNMENT_MISMATCH", f"wave {wave} assignment is shorter than the approved one")
    if _root(current[:count]) != approved:
        raise SigningRefused("ASSIGNMENT_MISMATCH", f"wave {wave} assignment is not the approved one")
    if wave < last_wave(row) and len(current) != count:
        raise SigningRefused("ASSIGNMENT_MISMATCH", f"wave {wave} assignment has VINs past the approved ones")
    if resolved_minus_remainder is not None:
        eligible = set(resolved_minus_remainder)
        tail = current[count:]
        m = _signed_vin_count(row, wave, current, count)
        if any(v not in eligible for v in current[m:]):
            raise SigningRefused("ASSIGNMENT_MISMATCH",
                                 f"wave {wave} holds VINs past the approved ones that are not late joiners")
        if len(set(tail)) != len(tail) or set(tail) & set(current[:count]):
            raise SigningRefused("ASSIGNMENT_MISMATCH", f"wave {wave} repeats a VIN past the approved ones")
        if tail and wave > 1:
            if earlier_vins is None:
                raise SigningRefused("ASSIGNMENT_MISMATCH", f"wave {wave} tail checked without the earlier waves")
            if set(tail) & set(earlier_vins):
                raise SigningRefused("ASSIGNMENT_MISMATCH", f"wave {wave} holds a VIN of an earlier wave")


def _signed_vin_count(row: dict, wave: int, current: list, count: int) -> int:
    """``m``, the length of *current*'s prefix covered by wave *wave*'s stored signed ``vin_merkle_root`` (review G5
    cycle 5 W1); ``count`` for a wave with no stored authorization (being opened). Refuses ASSIGNMENT_MISMATCH
    unless the stored ``signedVinCount`` is an int with ``count <= m <= len(current)`` and
    ``merkle_root(current[:m])`` is the stored root (a stored authorization without it is refused)."""
    stored = (row.get("authorizations") or {}).get(str(wave))
    if stored is None:
        return count
    m = _as_int(stored.get("signedVinCount")) if isinstance(stored, dict) else None   # DynamoDB returns Decimal
    if m is None or not count <= m <= len(current):
        raise SigningRefused("ASSIGNMENT_MISMATCH", f"wave {wave} authorization has no valid signedVinCount")
    if bytes.fromhex(_root(current[:m])) != _parse(stored).vin_merkle_root:
        raise SigningRefused("ASSIGNMENT_MISMATCH", f"wave {wave} assignment is not the one last signed")
    return m


def last_wave(row: dict) -> int:
    """Wave N, the campaign's final wave: late joiners are appended to its assignment (spec Design, line 997)."""
    return len(row.get("waves") or [])


def reissue_for_late_joiners(deps: OtaDeps, campaign_id: str, new_vins: list[str]) -> dict | None:
    """Append *new_vins* to the last wave's assignment and write ``CohortUpdated``; re-sign the last
    wave's authorization whenever the current assignment's root differs from the signed ``vin_merkle_root``
    (so a retry after a failed store re-signs), unless the campaign/wave is halted or cancelled, in
    which case the VINs are appended and None is returned (nothing signed or published).

    *new_vins* may be empty (review G5 cycle 2 W3): nothing is appended, and wave N is re-signed only when its
    assignment root differs from its signed root (a VIN appended by a run whose store or sign failed).

    The last wave is wave N, the campaign's final wave (Design "Cohort membership"), and only once wave N has a
    stored authorization; before that the call refuses WAVE_NOT_OPEN with nothing appended. ``CohortUpdated`` is
    published after the store, before ``WaveOpened``; a halted wave publishes it on resume."""
    return _reissue(deps, campaign_id, new_vins)


def resign_late_joiners(deps: OtaDeps, campaign_id: str) -> dict | None:
    """The late-joiner job's run with no new VINs: ``reissue_for_late_joiners`` over ``[]`` (re-signs wave N only
    when its assignment root differs from its signed ``vin_merkle_root``)."""
    return _reissue(deps, campaign_id, [])


def _reissue(deps: OtaDeps, campaign_id: str, new_vins: list[str]) -> dict | None:
    check_ascii_id(campaign_id, "campaignId")
    if not isinstance(new_vins, list):
        raise SigningRefused("INVALID_VINS", "new_vins must be a list")
    vins = [check_ascii_id(v, "vin") for v in new_vins]
    try:
        for v in vins:
            merkle.check_vin(v)             # refused before the append, not when the root is computed
    except merkle.InvalidVin:
        raise SigningRefused("INVALID_VINS", "VINs must be printable ASCII (0x21-0x7E)") from None
    row = _read_campaign(deps, campaign_id)
    if row.get("includeLateJoiners") is not True:
        raise SigningRefused("LATE_JOINERS_DISABLED", "campaign does not include late joiners")
    status = row.get("status")
    auths = row.get("authorizations") or {}
    if status not in (RUNNING, HALTED, CANCELLED) or not auths:
        raise SigningRefused("NOT_RUNNING", "campaign has not started")
    wave = last_wave(row)
    if str(wave) not in auths:
        raise SigningRefused("WAVE_NOT_OPEN", f"late joiners wait for the last wave ({wave}) to open")
    current = deps.assignments.vins(campaign_id, wave)
    check_approved_assignment(row, wave, current)       # cycle 3 W1: before the append and any sign
    to_add = [v for v in dict.fromkeys(vins) if v not in set(current)]
    if to_add:
        deps.assignments.append(campaign_id, wave, to_add)
    if status != RUNNING or _wave_halted(row, wave):
        return None   # appended; signing waits for resume (D28 W2)
    prev = _stored(row, wave)
    prev_msg = _parse(prev)
    # Re-sign whenever the signed root is not the current assignment's, not only when this call appended: a retry
    # after a failed store or sign finds nothing to append but still has VINs outside the signed root.
    after = deps.assignments.vins(campaign_id, wave)
    check_approved_assignment(row, wave, after)
    root = _root(after)
    if bytes.fromhex(root) == prev_msg.vin_merkle_root:
        return None
    now = deps.now_ms()
    msg = build_wave_authorization(row, wave, root,
                                   _start_approval_id(row), prev_msg.not_before_ms, prev_msg.not_after_ms, now,
                                   max_window_ms=MAX_EXTENDED_WINDOW_MS)
    return _sign_store_publish(deps, row, wave, msg, first_not_before_ms=_first_not_before(prev), prev=prev,
                               cohort_updated=True, kind="cohortUpdated", signed_vin_count=len(after))


def request_extension(deps: OtaDeps, actor: Actor, campaign_id: str, wave: int,
                      new_not_after_ms: int) -> dict:
    """Store an extension request for the wave's admission window.

    Stored as ``extensionRequests[str(wave)]`` = ``make_request(...)`` plus ``newNotAfterMs``. Refused
    if the wave is halted/cancelled, has no authorization, the new ``notAfter`` does not extend the
    window, or it exceeds ``firstNotBeforeMs + MAX_EXTENDED_WINDOW_MS`` (``EXTENSION_CAP``)."""
    require_user_token(actor)
    require_group(actor, ELIGIBLE_APPROVER_GROUPS)
    check_ascii_id(campaign_id, "campaignId")
    wave = _wave_number(wave)
    if not isinstance(new_not_after_ms, int) or isinstance(new_not_after_ms, bool):
        raise SigningRefused("INVALID_WINDOW", "new notAfter must be integer epoch ms")
    row = _read_campaign(deps, campaign_id)
    _refuse_halted(row, wave)
    prev = _stored(row, wave)
    first = _first_not_before(prev)
    _check_extension_cap(first, new_not_after_ms)
    if new_not_after_ms <= _parse(prev).not_after_ms:
        raise SigningRefused("INVALID_WINDOW", "an extension must move notAfter later")
    req = make_request(actor, _extension_hash(row, wave, new_not_after_ms, first), deps.now_ms())
    req["newNotAfterMs"] = new_not_after_ms
    upd = _Update(row)
    upd.set_entry("extensionRequests", str(wave), req)
    upd.require_running_unhalted()
    _apply(deps, row["campaignId"], upd)
    return req


def approve_extension(deps: OtaDeps, actor: Actor, campaign_id: str, wave: int) -> dict:
    """Second-person approval of the stored extension; re-signs with the new ``notAfter``.
    The approval is stored on the row as ``extensionApprovals[str(wave)] = {approvalId, sub, ...}`` (same shape as
    ``startApproval``) and its ``approvalId`` is the signed authorization's ``approval_id``.
    Refused if the wave is halted/cancelled or the total exceeds MAX_EXTENDED_WINDOW_MS."""
    require_user_token(actor)
    check_ascii_id(campaign_id, "campaignId")
    wave = _wave_number(wave)
    row = _read_campaign(deps, campaign_id)
    _refuse_halted(row, wave)
    req = (row.get("extensionRequests") or {}).get(str(wave))
    if not isinstance(req, dict):
        raise SigningRefused("NO_EXTENSION_REQUEST", f"no extension request for wave {wave}")
    done = (row.get("extensionApprovals") or {}).get(str(wave))
    if isinstance(done, dict) and done.get("requestedAtMs") == req.get("requestedAtMs"):
        raise SigningRefused("ALREADY_APPROVED", "this extension request was already approved")
    prev = _stored(row, wave)
    first = _first_not_before(prev)
    new_after = _as_int(req.get("newNotAfterMs"), strict=True)
    self_approved = check_approval(req, actor, _extension_hash(row, wave, new_after, first),
                                   admin_self_approval=deps.admin_self_approval)
    _check_extension_cap(first, new_after)
    prev_msg = _parse(prev)
    current = deps.assignments.vins(campaign_id, wave)
    eligible, earlier = wave_n_tail(deps, row, wave)    # cycle 4 W1: wave N's tail is checked too
    check_approved_assignment(row, wave, current, resolved_minus_remainder=eligible,
                              earlier_vins=earlier)     # cycle 3 W1: before any sign or write
    now = deps.now_ms()
    approval_id = f"appr-ext-{uuid.uuid4().hex}"
    msg = build_wave_authorization(row, wave, _root(current), approval_id,
                                   prev_msg.not_before_ms, new_after, now, max_window_ms=MAX_EXTENDED_WINDOW_MS)
    approval = {"approvalId": approval_id, "sub": actor.sub, "federatedIds": sorted(actor.federated_ids),
                "approvedAtMs": now, "requestedAtMs": req.get("requestedAtMs"), "newNotAfterMs": new_after,
                **approval_marks(actor, self_approved)}
    out = _sign_store_publish(deps, row, wave, msg, first_not_before_ms=first, prev=prev, kind="extension",
                              signed_vin_count=len(current),
                              extra=lambda upd: (upd.set_entry("extensionApprovals", str(wave), approval),
                                                 upd.require_equal(("extensionRequests", str(wave), "contentHash"),
                                                                   req.get("contentHash"))))
    # D34: the API's audit line reads ``selfApproved`` from the result.
    return dict(out, selfApproved=approval["selfApproved"]) if isinstance(out, dict) else out


def sign_on_resume(deps: OtaDeps, campaign_id: str, wave: int, approval_id: str) -> dict:
    """Issue a new authorization for a resumed wave, newer than the HOLD (D27 W2).

    Called after the resume cleared the halt (status ``RUNNING``, every halt of the wave has
    ``clearedAtMs``) and recorded ``resumeApprovals[] = {approvalId, sub, kind, waves, ...}``; refused
    (``NO_RESUME_APPROVAL``) unless a row with *approval_id* lists *wave* (D28). The window and ``firstNotBeforeMs`` are kept; the VIN root is recomputed from
    the current assignment (late joiners appended while halted). ``issuedAtMs`` is the current time,
    or ``holdIssuedAtMs + 1`` if the clock is not past the latest HOLD of the wave."""
    check_ascii_id(campaign_id, "campaignId")
    check_ascii_id(approval_id, "approvalId")
    wave = _wave_number(wave)
    row = _read_campaign(deps, campaign_id)
    _refuse_halted(row, wave)
    # D28: a halted wave gets a new authorization only through a resume approval row for that wave.
    if not any(isinstance(a, dict) and a.get("approvalId") == approval_id
               and wave in [_as_int(w) for w in a.get("waves") or []]
               for a in row.get("resumeApprovals") or []):
        raise SigningRefused("NO_RESUME_APPROVAL", f"no resume approval {approval_id} for wave {wave}")
    halts = [h for h in row.get("haltHistory") or [] if isinstance(h, dict) and _as_int(h.get("wave")) == wave]
    if not halts:
        raise SigningRefused("NOT_HALTED", f"wave {wave} has no halt to resume from")
    hold = _wave_hold(row, wave)
    prev = _stored(row, wave)
    prev_msg = _parse(prev)
    issued = max(deps.now_ms(), hold + 1)
    current = deps.assignments.vins(campaign_id, wave)
    eligible, earlier = wave_n_tail(deps, row, wave)    # cycle 4 W1: the last guard; _resume checks before its write
    check_approved_assignment(row, wave, current, resolved_minus_remainder=eligible,
                              earlier_vins=earlier)     # cycle 3 W1: before any sign or write
    root = _root(current)
    msg = build_wave_authorization(row, wave, root, approval_id, prev_msg.not_before_ms, prev_msg.not_after_ms,
                                   issued, max_window_ms=MAX_EXTENDED_WINDOW_MS)
    return _sign_store_publish(deps, row, wave, msg, first_not_before_ms=_first_not_before(prev), prev=prev,
                               cohort_updated=msg.vin_merkle_root != prev_msg.vin_merkle_root, kind="resume",
                               signed_vin_count=len(current))


# ── internals ────────────────────────────────────────────────────────────────

RUNNING, HALTED, CANCELLED = "RUNNING", "HALTED", "CANCELLED"
VEHICLE_STATUS_CAMPAIGN_INDEX = "campaignId-index"


def _as_int(value, *, strict: bool = False):
    """int for int/Decimal integral values (DynamoDB numbers); None (or ValueError if *strict*) otherwise."""
    if isinstance(value, bool):
        value = None
    if isinstance(value, int):
        return value
    if isinstance(value, Decimal) and value.is_finite() and value == value.to_integral_value():
        return int(value)
    if strict:
        raise ValueError(f"not an integer: {value!r}")
    return None


def _wave_number(value) -> int:
    n = _as_int(value)
    if n is None or n < 1:
        raise SigningRefused("INVALID_WAVE", "wave must be a positive integer")
    return n


def _read_campaign(deps: OtaDeps, campaign_id: str) -> dict:
    row = deps.campaigns.get_item(Key={"campaignId": campaign_id}, ConsistentRead=True).get("Item")
    if not row:
        raise SigningRefused("NOT_RUNNING", f"campaign {campaign_id} not found")
    return row


def _wave_halted(row: dict, wave: int) -> bool:
    return any(isinstance(h, dict) and _as_int(h.get("wave")) == wave and h.get("clearedAtMs") is None
               for h in row.get("haltHistory") or [])


def _wave_hold(row: dict, wave: int) -> int:
    """The latest HOLD ``issuedAtMs`` of the wave (``decidedAtMs`` for an entry without one)."""
    halts = [h for h in row.get("haltHistory") or [] if isinstance(h, dict) and _as_int(h.get("wave")) == wave]
    if not halts:
        raise SigningRefused("NOT_HALTED", f"wave {wave} has no halt to resume from")
    return max(_as_int(h.get("holdIssuedAtMs", h.get("decidedAtMs")), strict=True) for h in halts)


def _refuse_halted(row: dict, wave: int) -> None:
    """Step 1 of every trigger: refuse a cancelled or halted campaign, an open halt on the wave, or any
    status other than RUNNING."""
    status = row.get("status")
    if status == CANCELLED:
        raise SigningRefused("CANCELLED", "campaign is cancelled")
    if status == HALTED or _wave_halted(row, wave):
        raise SigningRefused("HALTED", f"campaign or wave {wave} is halted")
    if status != RUNNING:
        raise SigningRefused("NOT_RUNNING", f"campaign status is {status!r}")


def _start_approval_id(row: dict) -> str:
    approval_id = (row.get("startApproval") or {}).get("approvalId")
    if not approval_id:
        raise SigningRefused("NOT_RUNNING", "campaign has no start approval")
    return approval_id


def _root(vins: list[str]) -> str:
    try:
        return merkle.merkle_root(vins)
    except merkle.InvalidVin:
        raise SigningRefused("INVALID_VIN", "wave assignment holds a VIN outside printable ASCII") from None
    except ValueError:
        raise SigningRefused("EMPTY_WAVE", "wave has no assigned VINs") from None


def _stored(row: dict, wave: int) -> dict:
    stored = (row.get("authorizations") or {}).get(str(wave))
    if not isinstance(stored, dict):
        raise SigningRefused("INVALID_WAVE", f"wave {wave} has no authorization")
    return stored


def _raw(b) -> bytes:
    return bytes(getattr(b, "value", b))   # boto3 returns Binary for B attributes


def _parse(stored: dict) -> ota_pb2.WaveAuthorization:
    return ota_pb2.WaveAuthorization.FromString(_raw(stored["authorizationBytes"]))


def _first_not_before(stored: dict) -> int:
    first = _as_int(stored.get("firstNotBeforeMs"))
    if first is None:
        raise SigningRefused("INVALID_WINDOW", "stored authorization has no firstNotBeforeMs")
    return first


def _check_extension_cap(first_not_before_ms: int, new_not_after_ms: int) -> None:
    if new_not_after_ms - first_not_before_ms > MAX_EXTENDED_WINDOW_MS:
        raise SigningRefused("EXTENSION_CAP", "extension exceeds 14 days from the wave's first notBefore")


def _extension_hash(row: dict, wave: int, new_not_after_ms: int, first_not_before_ms: int) -> str:
    """Content an extension approval is bound to: campaign content, wave, first notBefore, new notAfter."""
    raw = json.dumps({"campaign": campaign_content_hash(row), "wave": wave, "firstNotBeforeMs": first_not_before_ms,
                      "newNotAfterMs": new_not_after_ms}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("ascii")).hexdigest()


class _Update:
    """Builds one conditional UpdateItem on the campaign row from what the consistent read saw."""

    def __init__(self, row: dict):
        self.row = row
        self.sets: list[str] = []
        self.conds: list[str] = []
        self.names: dict[str, str] = {}
        self.values: dict = {}

    def _name(self, n: str) -> str:
        alias = f"#n{len(self.names)}"
        self.names[alias] = n
        return alias

    def _value(self, v) -> str:
        ph = f":v{len(self.values)}"
        self.values[ph] = v
        return ph

    def set_entry(self, attr: str, key: str, value) -> None:
        """SET attr.key = value; SET attr = {key: value} when the map does not exist yet (conditioned on
        it still not existing, so a concurrent writer is not overwritten)."""
        a = self._name(attr)
        if isinstance(self.row.get(attr), dict):
            self.sets.append(f"{a}.{self._name(key)} = {self._value(value)}")
            self.conds.append(f"attribute_exists({a})")
        else:
            self.sets.append(f"{a} = {self._value({key: value})}")
            self.conds.append(f"attribute_not_exists({a})")

    def require_equal(self, path: tuple[str, ...], value) -> None:
        self.conds.append(f"{'.'.join(self._name(p) for p in path)} = {self._value(value)}")

    def require_absent(self, path: tuple[str, ...]) -> None:
        self.conds.append(f"attribute_not_exists({'.'.join(self._name(p) for p in path)})")

    def append_sign_log(self, entries: list[dict]) -> None:
        """Append *entries* to ``signLog``, conditioned on the list still having room for them (SIGN_LOG_MAX)."""
        a = self._name("signLog")
        self.sets.append(f"{a} = list_append(if_not_exists({a}, {self._value([])}), {self._value(list(entries))})")
        if isinstance(self.row.get("signLog"), list):
            self.conds.append(f"size({a}) <= {self._value(SIGN_LOG_MAX - len(entries))}")
        else:
            self.conds.append(f"attribute_not_exists({a})")

    def require_running_unhalted(self) -> None:
        """``status = RUNNING`` and no halt appended since the read (the read saw the wave not halted)."""
        self.require_equal(("status",), RUNNING)
        if "haltHistory" in self.row:
            self.require_equal(("haltHistory",), self.row["haltHistory"])
        else:
            self.require_absent(("haltHistory",))


def _apply(deps: OtaDeps, campaign_id: str, upd: _Update) -> None:
    try:
        deps.campaigns.update_item(Key={"campaignId": campaign_id}, UpdateExpression="SET " + ", ".join(upd.sets),
                                   ConditionExpression=" AND ".join(upd.conds),
                                   ExpressionAttributeNames=upd.names, ExpressionAttributeValues=upd.values)
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            raise SigningRefused("STORE_CONDITION_FAILED",
                                 "campaign changed (halted, cancelled or re-signed) before the store") from None
        raise


def check_sign_log_room(row: dict, n: int, refused=SigningRefused) -> None:
    """Refuse (before any sign) a store that would take the row's ``signLog`` past SIGN_LOG_MAX entries."""
    current = row.get("signLog")
    count = len(current) if isinstance(current, list) else 0
    if count + n > SIGN_LOG_MAX:
        raise refused("SIGN_LOG_FULL", f"signLog holds {count} entries; {n} more exceed {SIGN_LOG_MAX}")


def sign_logged(deps: OtaDeps, message: bytes, kind: str, ref: str, approval_id: str | None = None):
    """``(signature, signLog entry)``: reads the clock, then signs *message* (the entry's ``signedAtMs``).

    The key follows the kind (C1.2): a wave authorization (``AUTHORIZATION_KINDS``) is signed by
    ``deps.authorization_signer``, a manifest or software header (``RELEASE_KINDS``) by ``deps.signer``. A deps
    whose two signers are one object is refused before anything is signed: the car would refuse its offers (R8)."""
    if kind not in SIGN_LOG_KINDS:
        raise ValueError(f"unknown signLog kind {kind!r}")
    authorization_signer = getattr(deps, "authorization_signer", None)
    if authorization_signer is None and kind in AUTHORIZATION_KINDS:
        raise SigningRefused("NO_AUTHORIZATION_KEY", "no wave-authorization signer configured")
    if authorization_signer is not None and authorization_signer is deps.signer:
        raise SigningRefused("ONE_KEY_FOR_BOTH", "the release and wave-authorization signers must be different keys")
    signer = authorization_signer if kind in AUTHORIZATION_KINDS else deps.signer
    signed_at = deps.now_ms()
    signature = signer.sign(message)
    entry = {"kind": kind, "ref": ref, "signedAtMs": signed_at, "sha256": hashlib.sha256(_raw(message)).hexdigest()}
    if approval_id:
        entry["approvalId"] = approval_id
    return signature, entry


def log_sign_unstored(kind: str, message: bytes, signed_at_ms: int, **ids) -> None:
    """One JSON line (stdout, CloudWatch) for a signature whose conditional store was refused after
    ``signer.sign``; the ``kms:Sign`` reconciliation job matches these instead of a stored row (D28)."""
    print(json.dumps({"event": "ota_sign_unstored", "sha256": hashlib.sha256(_raw(message)).hexdigest(),
                      "kind": kind, "signedAtMs": signed_at_ms, **ids}, sort_keys=True))


def _sign_store_publish(deps: OtaDeps, row: dict, wave: int, msg: ota_pb2.WaveAuthorization, *,
                        first_not_before_ms: int, prev: dict | None, kind: str, signed_vin_count: int,
                        cohort_updated: bool = False, extra=None) -> dict:
    """Steps 2-4: sign, conditional store (RUNNING, no new halt, the authorization being replaced is
    unchanged or, for a new wave, absent, ``signLog`` has room) with the *kind* ledger entry appended, then
    publish. A refused store logs ``ota_sign_unstored``. The stored authorization carries ``signedVinCount``,
    the number of VINs its ``vin_merkle_root`` covers (review G5 cycle 5 W1)."""
    campaign_id = row["campaignId"]
    data = serialize_authorization(msg)
    check_sign_log_room(row, 1)
    approval_id = msg.approval_id if kind in ("start", "extension", "resume") else None
    signature, entry = sign_logged(deps, data, kind, str(wave), approval_id)
    signed_at = entry["signedAtMs"]
    stored = {"wave": wave, "authorizationBytes": data, "signatureDer": signature,
              "firstNotBeforeMs": first_not_before_ms, "signedVinCount": signed_vin_count}
    upd = _Update(row)
    upd.set_entry("authorizations", str(wave), stored)
    upd.require_running_unhalted()
    if prev is None:
        upd.require_absent(("authorizations", str(wave)))
    else:
        upd.require_equal(("authorizations", str(wave), "authorizationBytes"), prev["authorizationBytes"])
    upd.append_sign_log([entry])
    if extra is not None:
        extra(upd)
    try:
        _apply(deps, campaign_id, upd)
    except Exception:
        log_sign_unstored("waveAuthorization", data, signed_at, campaignId=campaign_id, wave=wave)
        raise
    if cohort_updated:
        deps.control.publish({"type": "CohortUpdated", "key": f"{campaign_id}#COHORT", "campaignId": campaign_id,
                              "wave": wave, "issuedAtMs": msg.issued_at_ms})
    _publish_opened(deps, campaign_id, wave, stored)
    return stored


def _publish_opened(deps: OtaDeps, campaign_id: str, wave: int, stored: dict) -> None:
    """Publish ``WaveOpened`` from a stored authorization's exact bytes (first publish and every republish)."""
    data, signature = _raw(stored["authorizationBytes"]), _raw(stored["signatureDer"])
    issued = ota_pb2.WaveAuthorization.FromString(data).issued_at_ms
    swa = ota_pb2.SignedWaveAuthorization(authorization_bytes=data, signature_der=signature)
    deps.control.publish({"type": "WaveOpened", "key": f"{campaign_id}#{wave}#OPEN", "campaignId": campaign_id,
                          "wave": wave, "issuedAtMs": issued,
                          "signedAuthorization": base64.b64encode(swa.SerializeToString()).decode("ascii")})
