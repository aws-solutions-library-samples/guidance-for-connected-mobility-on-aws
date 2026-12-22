# SPDX-License-Identifier: Apache-2.0
"""Critical-event forwarder: ``cms-<stage>-critical-events`` stream (``NEW_IMAGE``) -> MSK ``OTA_CE_TOPIC``.

The table (PK ``vehicleId``, SK ``episodeKey``) also carries marker (``OPEN#...``) and coverage (``COV#...``)
items, so only INSERT/MODIFY images whose ``episodeKey`` starts with ``EP#`` and whose ``status`` is ``OPEN``
are forwarded. Episodes with ``family = geofence`` are dropped too: fences are not vehicle-health events
(spec 2026-12-12-geofencing, decision 27). The record is ``{"vehicleId", "alertCode", "openedAtCarMs", "episodeKey"}`` keyed by ``vehicleId``;
``episodeKey`` (the row's SK) lets the status app count one episode once across repeated MODIFYs and redeliveries.

Partial batch response: a failed publish is returned in ``batchItemFailures``. Processing stops at the first
failure and every later forwardable record is reported too, so per-vehicle order holds on the retry (Lambda
resumes from the lowest failed sequence number). A record with a missing or malformed field is skipped with a
log line and a counter; it is not a failure, because a retry cannot fix it.

Environment: ``OTA_CE_TOPIC``, ``OTA_MSK_BOOTSTRAP``, ``AWS_REGION``.
"""
from __future__ import annotations

import logging
import os
from typing import Any

from services.ota.control_publisher import MskPublisher

log = logging.getLogger("ota_ce_forwarder")
log.setLevel(logging.INFO)

FORWARDED_EVENTS = ("INSERT", "MODIFY")
EPISODE_PREFIX = "EP#"
OPEN_STATUS = "OPEN"
GEOFENCE_FAMILY = "geofence"

# Cumulative per warm container; each invocation's counts are logged.
counters = {"forwarded": 0, "filtered": 0, "skipped_malformed": 0, "failed": 0}

_publisher: Any = None


def _get_publisher() -> Any:
    global _publisher
    if _publisher is None:
        region = os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION", "")
        _publisher = MskPublisher(os.environ.get("OTA_CE_TOPIC", ""), os.environ.get("OTA_MSK_BOOTSTRAP", ""),
                                  region)
    return _publisher


def _s(image: dict, name: str) -> str | None:
    v = (image.get(name) or {}).get("S")
    return v if isinstance(v, str) and v else None


def _n(image: dict, name: str) -> int | None:
    v = (image.get(name) or {}).get("N")
    if not isinstance(v, str):
        return None
    try:
        return int(v)
    except ValueError:
        return None


class _Malformed(Exception):
    pass


def to_payload(record: dict) -> dict | None:
    """The forwarded payload for a stream record, ``None`` if it is filtered out, or raises ``_Malformed``."""
    if record.get("eventName") not in FORWARDED_EVENTS:
        return None
    image = (record.get("dynamodb") or {}).get("NewImage")
    if not isinstance(image, dict):
        raise _Malformed("no NewImage")
    episode_key = _s(image, "episodeKey")
    if episode_key is None:
        raise _Malformed("no episodeKey")
    if not episode_key.startswith(EPISODE_PREFIX) or _s(image, "status") != OPEN_STATUS:
        return None
    if _s(image, "family") == GEOFENCE_FAMILY:
        return None
    vehicle_id, alert_code, opened = _s(image, "vehicleId"), _s(image, "alertCode"), _n(image, "openedAtCarMs")
    if vehicle_id is None or alert_code is None or opened is None:
        raise _Malformed(f"episode {episode_key} lacks vehicleId/alertCode/openedAtCarMs")
    return {"vehicleId": vehicle_id, "alertCode": alert_code, "openedAtCarMs": opened, "episodeKey": episode_key}


def handler(event: dict, context: Any = None, publisher: Any = None) -> dict:
    pub = publisher if publisher is not None else _get_publisher()
    failures: list[dict] = []
    stats = dict.fromkeys(counters, 0)
    for record in event.get("Records") or []:
        seq = (record.get("dynamodb") or {}).get("SequenceNumber")
        try:
            payload = to_payload(record)
        except _Malformed as exc:
            stats["skipped_malformed"] += 1
            log.warning("ota_ce_forwarder skip malformed record seq=%s: %s", seq, exc)
            continue
        if payload is None:
            stats["filtered"] += 1
            continue
        if failures:  # an earlier record failed: retry this one after it, in order
            failures.append({"itemIdentifier": seq})
            continue
        try:
            pub.send(payload["vehicleId"], payload)
        except Exception as exc:  # noqa: BLE001  (any send failure is a retryable batch item failure)
            stats["failed"] += 1
            log.error("ota_ce_forwarder publish failed seq=%s vehicleId=%s: %s", seq, payload["vehicleId"], exc)
            failures.append({"itemIdentifier": seq})
            continue
        stats["forwarded"] += 1
    for k, v in stats.items():
        counters[k] += v
    log.info("ota_ce_forwarder batch %s", stats)
    return {"batchItemFailures": failures}
