# SPDX-License-Identifier: Apache-2.0
"""Recall link check at campaign create (SDV OTA D-223b).

A campaign's ``recallCampaignId`` must name a recall ADP has issued, and that recall must cover the campaign's
model. The source is the recall campaign index the CMS Fleet Intelligence hourly recall refresh writes after a
successful recall publish (D-223a): one JSON object,
``{"schemaVersion": 1, "computed_at": <ISO UTC>, "campaigns": [{"campaign_id", "recall_class", "models"}]}``.

Refusals (all 409 through api.py's mapping, like the other state refusals):

* ``RECALL_SOURCE_UNAVAILABLE`` the index is not configured, missing, unreadable, too large, malformed, older than
  26 h or dated more than 5 min in the future. Fail closed: nothing about the index is trusted partially.
* ``RECALL_NOT_FOUND`` the id is not in the index.
* ``RECALL_MODEL_MISMATCH`` no ASCII model ``m`` of the recall has ``f"MERIDIAN-{m.upper()}" == campaign model``
  (the ``modelManifestName`` convention of the enrol and seed scripts). Model years are not checked.

The check runs at create and again at ``request_start`` before any assignment is written (security p223 S3), so a
recall withdrawn or re-scoped after create refuses the start with the same codes.
"""
from __future__ import annotations

import datetime
import json
from typing import Any, Callable

from services.ota.approvals import OtaRefused

INDEX_SCHEMA_VERSION = 1
MAX_AGE_SECONDS = 26 * 3600          # FI's recall cache limit (G6-1); the refresh runs hourly
MAX_FUTURE_SKEW_SECONDS = 5 * 60
MAX_INDEX_BYTES = 1024 * 1024        # the catalog is tens of campaigns; anything this large is not the index
MODEL_PREFIX = "MERIDIAN-"


class RecallLinkRefused(OtaRefused):
    pass


def _unavailable(reason: str) -> RecallLinkRefused:
    return RecallLinkRefused("RECALL_SOURCE_UNAVAILABLE", f"recall index unavailable ({reason})")


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def parse_index(raw: Any, now_ms: int) -> dict[str, dict]:
    """The index's campaigns by id; raises ``RECALL_SOURCE_UNAVAILABLE`` unless *raw* is a fresh, well-formed index."""
    if not isinstance(raw, (bytes, bytearray)):
        raise _unavailable("unreadable")
    if len(raw) > MAX_INDEX_BYTES:
        raise _unavailable("too large")
    try:
        doc = json.loads(bytes(raw).decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise _unavailable("malformed") from None
    if not isinstance(doc, dict) or not _is_int(doc.get("schemaVersion")) \
            or doc["schemaVersion"] != INDEX_SCHEMA_VERSION:
        raise _unavailable("malformed")
    ts = doc.get("computed_at")
    if not isinstance(ts, str) or len(ts) > 64:
        raise _unavailable("malformed")
    try:
        computed_at = datetime.datetime.fromisoformat(ts)
    except ValueError:
        raise _unavailable("malformed") from None
    if computed_at.tzinfo is None:
        raise _unavailable("malformed")
    age = now_ms / 1000.0 - computed_at.timestamp()
    if age > MAX_AGE_SECONDS:
        raise _unavailable("stale")
    if -age > MAX_FUTURE_SKEW_SECONDS:
        raise _unavailable("dated in the future")
    campaigns = doc.get("campaigns")
    if not isinstance(campaigns, list):
        raise _unavailable("malformed")
    out: dict[str, dict] = {}
    for c in campaigns:
        if not isinstance(c, dict):
            raise _unavailable("malformed")
        cid, rclass, models = c.get("campaign_id"), c.get("recall_class"), c.get("models")
        if (not isinstance(cid, str) or not cid or not isinstance(rclass, str) or not rclass
                or not isinstance(models, list) or not all(isinstance(m, str) and m for m in models)
                or cid in out):
            raise _unavailable("malformed")
        out[cid] = {"campaign_id": cid, "recall_class": rclass, "models": list(models)}
    return out


def model_covered(models: list[str], campaign_model: Any) -> bool:
    """True when a recall model names the campaign's thing type (``MERIDIAN-<MODEL>``).

    Only ASCII index models are compared (security p223 S2): Unicode ``str.upper()`` folds ``"ı"`` to ``"I"`` and
    ``"ß"`` to ``"SS"``, so a non-ASCII model name could otherwise collide with an ASCII thing type."""
    return isinstance(campaign_model, str) and any(
        m.isascii() and f"{MODEL_PREFIX}{m.upper()}" == campaign_model for m in models)


def check_recall_link(read_index: Callable[[], bytes] | None, now_ms: int, recall_campaign_id: str,
                      campaign_model: Any) -> dict:
    """Return the index entry for *recall_campaign_id*, or refuse (see the module docstring)."""
    if read_index is None:
        raise _unavailable("not configured")
    try:
        raw = read_index()
    except Exception:  # noqa: BLE001 - missing key, access denied, throttling, network: all fail closed
        raise _unavailable("unreadable") from None
    campaigns = parse_index(raw, now_ms)
    entry = campaigns.get(recall_campaign_id)
    if entry is None:
        raise RecallLinkRefused("RECALL_NOT_FOUND", f"recall {recall_campaign_id} is not an issued recall")
    if not model_covered(entry["models"], campaign_model):
        raise RecallLinkRefused("RECALL_MODEL_MISMATCH",
                                f"recall {recall_campaign_id} does not cover model {campaign_model}")
    return entry


def s3_index_reader(s3: Any, bucket: str, key: str) -> Callable[[], bytes]:
    """A reader of the index object; reads at most MAX_INDEX_BYTES + 1 bytes so an oversized object is refused."""
    if not bucket or not key:
        raise RuntimeError("recall index reader needs the bucket and the key")

    def read() -> bytes:
        body = s3.get_object(Bucket=bucket, Key=key)["Body"]
        try:
            return body.read(MAX_INDEX_BYTES + 1)
        finally:
            close = getattr(body, "close", None)
            if close is not None:
                close()

    return read
