# SPDX-License-Identifier: Apache-2.0
"""Non-HTTP entry points of the OTA API function (D27 W1, D28 W1, Design "Cohort membership").

Both run in the OTA API function under its role, so the signer set does not grow (D27):

* ``control_handler``: the MSK event-source mapping on ``ota-control``. A ``<campaignId>#<wave>#READY`` record is a
  wake-up for ``signing.on_wave_ready`` (its value is not read, D28 W1); the wave in the key is the wave to open.
  Every other key the topic carries is ignored by design (``IGNORED_SUFFIXES``). An unknown or undecodable key
  raises, and so does any failure from ``on_wave_ready`` except a terminal refusal (``TERMINAL_REFUSAL_CODES``:
  the campaign or wave is halted or cancelled, the campaign is not RUNNING, the wave cannot be opened, or its
  assignment differs from the approved root), which
  no retry can change: it is logged with the EMF metric ``ControlRefused`` and the record is acknowledged.
* ``late_joiner_job``: the 15-minute schedule. For each ``RUNNING`` campaign with ``includeLateJoiners`` whose last
  wave (wave N) is open, the cohort is re-resolved through ``OtaDeps.cohort_source`` and the VINs in no wave
  assignment and not in the start-time remainder go to ``signing.reissue_for_late_joiners`` (appended to wave N).
"""
from __future__ import annotations

import base64
import binascii
import json
import logging

from services.ota import cohort, merkle, signing  # noqa: F401  (cohort: tests patch control.cohort)
from services.ota.approvals import OtaRefused
from services.ota.deps import OtaDeps

log = logging.getLogger(__name__)
log.setLevel(logging.INFO)

KAFKA_EVENT_SOURCE = "aws:kafka"
JOB_MARKER_KEY = "otaJob"
LATE_JOINER_JOB = "late-joiners"
CAMPAIGN_STATUS_INDEX = "status-index"   # campaigns GSI, partition key ``status`` (ota_stack.py)

READY_SUFFIX = "READY"
# ota-control keys (D30) this consumer does not act on: per-wave halt/open, per-campaign cancel/cohort.
IGNORED_WAVE_SUFFIXES = frozenset({"HALT", "OPEN"})
IGNORED_CAMPAIGN_SUFFIXES = frozenset({"CANCEL", "COHORT"})
IGNORED_SUFFIXES = IGNORED_WAVE_SUFFIXES | IGNORED_CAMPAIGN_SUFFIXES

# Refusals a retry cannot change; every other exception (KMS, DynamoDB, a lost store race, failing evidence)
# raises so the mapping retries the batch.
TERMINAL_REFUSAL_CODES = frozenset({"HALTED", "CANCELLED", "NOT_RUNNING", "INVALID_WAVE", "ASSIGNMENT_MISMATCH"})
METRIC_NAMESPACE = "CMS/Ota"
CONTROL_REFUSED_METRIC = "ControlRefused"
LATE_JOINER_REFUSED_METRIC = "LateJoinerRefused"
REMAINDER_MISMATCH = signing.REMAINDER_MISMATCH
# Late-joiner refusals a retry cannot change: listed under ``refused`` with EMF ``LateJoinerRefused``, not failed.
JOB_REFUSAL_CODES = frozenset({REMAINDER_MISMATCH, "ASSIGNMENT_MISMATCH"})


class ControlRecordError(ValueError):
    """An ``ota-control`` record this consumer cannot classify; raised so the batch is retried, never dropped."""


def is_kafka_event(event) -> bool:
    return isinstance(event, dict) and event.get("eventSource") == KAFKA_EVENT_SOURCE


def is_late_joiner_job(event) -> bool:
    return isinstance(event, dict) and event.get(JOB_MARKER_KEY) == LATE_JOINER_JOB


def _decode_key(record: dict) -> str:
    raw = record.get("key") if isinstance(record, dict) else None
    if not isinstance(raw, str) or not raw:
        raise ControlRecordError("ota-control record has no key")
    try:
        return base64.b64decode(raw, validate=True).decode("utf-8")
    except (binascii.Error, ValueError, UnicodeDecodeError):
        raise ControlRecordError("ota-control record key is not base64 UTF-8") from None


def classify_key(key: str) -> tuple[str, str, int | None]:
    """Return ``(suffix, campaignId, wave)`` for a D30 key; wave is None for per-campaign keys.
    Raises ControlRecordError for anything that is not a known key shape."""
    head, sep, suffix = key.rpartition("#")
    if not sep or not head:
        raise ControlRecordError(f"unknown ota-control key {key!r}")
    if suffix in IGNORED_CAMPAIGN_SUFFIXES:
        return suffix, head, None
    if suffix == READY_SUFFIX or suffix in IGNORED_WAVE_SUFFIXES:
        campaign_id, sep, wave = head.rpartition("#")
        if not sep or not campaign_id or not wave.isascii() or not wave.isdigit() or int(wave) < 1:
            raise ControlRecordError(f"ota-control key {key!r} has no valid wave")
        return suffix, campaign_id, int(wave)
    raise ControlRecordError(f"unknown ota-control key {key!r}")


def control_handler(deps: OtaDeps, event: dict) -> dict:
    """Process every record of an MSK event (``records`` = ``{"<topic>-<partition>": [record, ...]}``) in order.
    Returns counts; raises on the first unknown key or non-terminal failure of a wave open."""
    batches = event.get("records")
    if not isinstance(batches, dict):
        raise ControlRecordError("MSK event has no records map")
    opened = ignored = 0
    for partition in sorted(batches):
        records = batches[partition]
        if not isinstance(records, list):
            raise ControlRecordError(f"MSK records for {partition} are not a list")
        for record in records:
            suffix, campaign_id, wave = classify_key(_decode_key(record))
            if suffix != READY_SUFFIX:
                ignored += 1
                continue
            try:
                _, signed = signing.open_wave(deps, {"campaignId": campaign_id, "wave": wave})
            except OtaRefused as e:
                if e.code not in TERMINAL_REFUSAL_CODES:
                    raise
                _emit_control_refused(deps, campaign_id, wave, e.code)
                continue
            opened += 1 if signed else 0
            log.info(json.dumps({"event": "ota_wave_ready", "campaignId": campaign_id, "wave": wave,
                                 "signed": signed}, sort_keys=True))
    return {"opened": opened, "ignored": ignored}


def _emit_control_refused(deps: OtaDeps, campaign_id: str, wave: int, code: str) -> None:
    """One EMF line (stdout, so CloudWatch extracts it) for an acknowledged terminal refusal."""
    _emit_metric(deps, CONTROL_REFUSED_METRIC, {"event": "ota_control_refused", "code": code,
                                                "campaignId": campaign_id, "wave": wave})


def _emit_metric(deps: OtaDeps, metric: str, fields: dict) -> None:
    """One EMF line (stdout) counting *metric* once, with *fields* as log properties."""
    print(json.dumps({
        "_aws": {"Timestamp": deps.now_ms(),
                 "CloudWatchMetrics": [{"Namespace": METRIC_NAMESPACE, "Dimensions": [[]],
                                        "Metrics": [{"Name": metric, "Unit": "Count"}]}]},
        metric: 1, **fields}, sort_keys=True))


# ── late joiners ─────────────────────────────────────────────────────────────


def _running_campaign_ids(deps: OtaDeps) -> list[str]:
    """Every ``RUNNING`` campaign id from the status index (all pages)."""
    kwargs = {"IndexName": CAMPAIGN_STATUS_INDEX, "KeyConditionExpression": "#s = :s",
              "ExpressionAttributeNames": {"#s": "status"}, "ExpressionAttributeValues": {":s": signing.RUNNING}}
    ids: list[str] = []
    while True:
        page = deps.campaigns.query(**kwargs)
        ids.extend(i["campaignId"] for i in page.get("Items") or [] if isinstance(i.get("campaignId"), str))
        last = page.get("LastEvaluatedKey")
        if not last:
            return ids
        kwargs["ExclusiveStartKey"] = last


def new_late_joiners(deps: OtaDeps, row: dict) -> list[str]:
    """VINs the cohort resolves to now that are in no wave assignment of the campaign and not in the remainder
    recorded at start, sorted. Refuses REMAINDER_MISMATCH (nothing returned) unless ``remainder.json`` exists
    and its root equals the approved ``startRequest.remainderRoot`` (``signing.resolved_minus_remainder``)."""
    eligible = signing.resolved_minus_remainder(deps, row)
    campaign_id = row["campaignId"]
    # Review G5 cycle 3 W1: ``assigned`` is read from the assignment objects, so each is checked against the
    # approved roots and counts first (wave N's VINs past its count must be late joiners in no earlier wave); a
    # tampered object refuses ASSIGNMENT_MISMATCH here, before any late joiner is computed, appended or signed.
    n_waves = len(row.get("waves") or [])
    assigned: set[str] = set()
    for n in range(1, n_waves + 1):
        current = deps.assignments.vins(campaign_id, n)
        last = n == n_waves
        signing.check_approved_assignment(row, n, current, resolved_minus_remainder=eligible if last else None,
                                          earlier_vins=frozenset(assigned) if last else None)
        assigned.update(current)
    candidates = sorted(eligible - assigned)
    # One VIN rule (review G5 cycle 2): a registry VIN that is not a single MQTT topic level is never appended or
    # signed; it is logged and counted (alarmed LateJoinerRefused) so the campaign's valid late joiners still join.
    valid, invalid = [], 0
    for v in candidates:
        try:
            valid.append(merkle.check_vin(v))
        except merkle.InvalidVin:
            invalid += 1
    if invalid:
        log.error(json.dumps({"event": "ota_late_joiners_refused", "campaignId": campaign_id, "code": "INVALID_VIN",
                              "count": invalid}, sort_keys=True))
        _emit_metric(deps, LATE_JOINER_REFUSED_METRIC, {"event": "ota_late_joiners_refused", "code": "INVALID_VIN",
                                                        "campaignId": campaign_id})
    return valid


def late_joiner_job(deps: OtaDeps) -> dict:
    """Re-resolve every RUNNING late-joiner campaign whose last wave (wave N) is open and re-issue wave N over
    the new VINs; with no new VIN the re-issue path still runs (``signing.resign_late_joiners``) and re-signs wave N
    when its assignment root differs from the signed one, so a run whose store or sign failed is repaired by the
    next (review G5 cycle 2 W3). A campaign whose wave N has no authorization yet is skipped. A campaign whose
    remainder fails
    its root check is refused (nothing appended or signed, logged, EMF ``LateJoinerRefused``) and listed under
    ``refused``. Any other failure does not stop the others; the job raises at the end if any failed."""
    reissued, refused, failed = [], [], []
    for campaign_id in _running_campaign_ids(deps):
        try:
            row = deps.campaigns.get_item(Key={"campaignId": campaign_id}, ConsistentRead=True).get("Item")
            if not row or row.get("status") != signing.RUNNING or row.get("includeLateJoiners") is not True:
                continue
            if str(signing.last_wave(row)) not in (row.get("authorizations") or {}):
                continue    # late joiners go to wave N only once it is open
            vins = new_late_joiners(deps, row)
            if vins:
                signing.reissue_for_late_joiners(deps, campaign_id, vins)
            elif signing.resign_late_joiners(deps, campaign_id) is None:
                continue    # no new VIN and wave N's signed root is current
            reissued.append(campaign_id)
            log.info(json.dumps({"event": "ota_late_joiners", "campaignId": campaign_id, "added": len(vins)},
                                sort_keys=True))
        except OtaRefused as e:
            if e.code not in JOB_REFUSAL_CODES:
                log.exception("late-joiner re-issue failed: %s", campaign_id)
                failed.append(campaign_id)
                continue
            log.error(json.dumps({"event": "ota_late_joiners_refused", "campaignId": campaign_id, "code": e.code},
                                 sort_keys=True))
            _emit_metric(deps, LATE_JOINER_REFUSED_METRIC, {"event": "ota_late_joiners_refused", "code": e.code,
                                                            "campaignId": campaign_id})
            refused.append(campaign_id)
        except Exception:
            log.exception("late-joiner re-issue failed: %s", campaign_id)
            failed.append(campaign_id)
    if failed:
        raise RuntimeError(f"late-joiner job failed for {len(failed)} campaign(s): {', '.join(failed)}")
    out = {"reissued": reissued}
    if refused:
        out["refused"] = refused
    return out
