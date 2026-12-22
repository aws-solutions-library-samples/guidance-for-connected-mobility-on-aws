# SPDX-License-Identifier: Apache-2.0
"""Software catalog (``cms-<stage>-sw-catalog``, pk packageId, sk version): register, then finalize.

``register_version`` writes a ``PENDING`` row holding the expected artifact digest and software-header fields, and
returns where to upload the artifact. ``finalize_version`` checks the uploaded artifact's SHA-256 and the header
fields reported in the body against that row, reads the stored object to compute its size, SHA-256 and 4 MiB range
digests (the manifest's ``size``/``rangeBytes``/``rangeSha256``; the stored SHA-256 must equal the registered one),
refuses an object carrying a bench-flavour agent marker (``BENCH_AGENT_MARKER``),
encodes the header (unsigned; its digest is kept on the row), and moves ``PENDING -> FINAL`` with a conditional
write. Bundle publishes build headers only from ``FINAL`` rows (transitions._catalog_entry). Registration also
stores ``bankLayout`` (``single`` | ``dual``, the package's hardware); finalize keeps it, and the release signer adds
a rollback image (the fromVersion row) for every ``single`` target.

Finalize signs nothing (D26 C1.1): a catalog row is not released to any channel by itself; ``publish_rc`` and
``approve_promotion`` sign every header with the channel they publish to.
"""
from __future__ import annotations

import hashlib
import re

from botocore.exceptions import ClientError

from services.ota import transitions
from services.ota.approvals import SW_RELEASE_MANAGER, Actor, OtaRefused, check_ascii_id, require_group, \
    require_user_token
from services.ota.deps import OtaDeps

CATALOG_PENDING = "PENDING"
CATALOG_FINAL = transitions.CATALOG_FINAL
CATALOG_HEADER_CHANNEL = "DEV"
ARTIFACT_PREFIX = "ota/artifacts"
RANGE_BYTES = 4 * 1024 * 1024            # D3: 4 MiB ranges; signed into the manifest as rangeBytes
MAX_ARTIFACT_BYTES = 1024 * 1024 * 1024  # 256 range digests; finalize hashes the object inside one API call

_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")   # one S3 key segment: no "/", no leading "."
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_U16, _U32 = 0xFFFF, 0xFFFFFFFF
# Fields the finalize body must report and that must equal what registration stored.
CHECKED_FIELDS = ("sha256", "headerDigest", "blockId", "rollbackCounter", "hardwareIds", "addressRanges")
BANK_LAYOUTS = transitions.BANK_LAYOUTS   # the package's hardware: "single" needs a rollback image in the manifest
# The marker a bench-flavour SDV TCU agent carries (SDV edge/ota-extension/src/offer/car_config.cpp). A bench agent
# accepts QA releases and reports the fleet TCU hardware id, so finalize refuses any artifact containing it: no
# catalog row, so nothing can sign it (SDV prompt 273 W2, security p273 c1 S2 (b); prompt 293). Every package is
# scanned, not only TCU ones, because the hardware ids a release manager registers are not evidence of what the
# bytes are. The SDV fleet supervisor refuses the same marker on the car (reason "flavour").
BENCH_AGENT_MARKER = b"meridian-ota-agent-flavour=bench"


class CatalogRefused(OtaRefused):
    pass


def register_version(deps: OtaDeps, actor: Actor, package_id: str, version: str, body: dict) -> dict:
    """Write a PENDING row (condition ``attribute_not_exists(packageId)``) and return the upload target
    ``{"packageId", "version", "artifactKey", "upload"}``. Nothing is written if presigning is unavailable."""
    require_user_token(actor)
    require_group(actor, {SW_RELEASE_MANAGER})
    package_id = _segment(package_id, "packageId")
    version = _segment(version, "version")
    transitions._software_version(version)              # MAJOR.MINOR.PATCH, as the header encodes it
    if not isinstance(body, dict):
        raise CatalogRefused("INVALID_BODY", "body must be an object")
    model = _segment(body.get("model"), "model")
    bank_layout = body.get("bankLayout")
    if not isinstance(bank_layout, str) or bank_layout not in BANK_LAYOUTS:
        raise CatalogRefused("INVALID_BODY", "bankLayout must be 'single' or 'dual'")
    expected = _header_spec(body)
    if deps.presign_upload is None:
        raise CatalogRefused("UPLOAD_UNAVAILABLE", "no upload presigner configured")
    key = f"{ARTIFACT_PREFIX}/{model}/{package_id}/{version}/{package_id}-{version}.bin"
    upload = deps.presign_upload(key, expected["sha256"])
    row = {"packageId": package_id, "version": version, "status": CATALOG_PENDING, "model": model,
           "bankLayout": bank_layout, "artifactKey": key, **expected, "registeredBy": actor.sub,
           "registeredAtMs": deps.now_ms()}
    try:
        deps.catalog.put_item(Item=row, ConditionExpression="attribute_not_exists(#p)",
                              ExpressionAttributeNames={"#p": "packageId"})
    except ClientError as e:
        _reraise(e, "package version already registered")
    return {"packageId": package_id, "version": version, "artifactKey": key, "upload": upload}


def finalize_version(deps: OtaDeps, actor: Actor, package_id: str, version: str, body: dict) -> dict:
    """PENDING -> FINAL after the reported artifact SHA-256 and header fields equal the registered ones;
    stores the encoded (unsigned) DEV header record and signs nothing. Returns the stored header record."""
    require_user_token(actor)
    require_group(actor, {SW_RELEASE_MANAGER})
    package_id = _segment(package_id, "packageId")
    version = _segment(version, "version")
    if not isinstance(body, dict):
        raise CatalogRefused("INVALID_BODY", "body must be an object")
    reported = _header_spec(body)
    row = deps.catalog.get_item(Key={"packageId": package_id, "version": version}, ConsistentRead=True).get("Item")
    if not row:
        raise CatalogRefused("NOT_FOUND", f"package {package_id} {version} is not registered")
    if row.get("status") != CATALOG_PENDING:
        raise CatalogRefused("ILLEGAL_TRANSITION", f"catalog row {row.get('status')!r} cannot be finalized")
    if reported["sha256"] != row.get("sha256"):
        raise CatalogRefused("DIGEST_MISMATCH", "uploaded artifact SHA-256 differs from the registered digest")
    for f in CHECKED_FIELDS[1:]:                       # the software header's own fields
        if reported[f] != row.get(f):
            raise CatalogRefused("HEADER_MISMATCH", f"software header {f} differs from the registered value")
    measured = _measure_artifact(deps, row["artifactKey"])
    if measured["sha256"] != row.get("sha256"):
        raise CatalogRefused("DIGEST_MISMATCH", "stored artifact SHA-256 differs from the registered digest")
    fields = transitions._header_fields(row)
    header = transitions._encode_header(CATALOG_HEADER_CHANNEL,
                                        {"targetId": package_id, "toVersion": version,
                                         "headerDigest": row["headerDigest"]}, fields)
    record = {"headerBytes": header, "headerSha256": hashlib.sha256(header).hexdigest(),
              "headerChannel": CATALOG_HEADER_CHANNEL}   # unsigned: signing happens only at publish (D26 C1.1)
    upd = transitions._Update()
    upd.set("status", CATALOG_FINAL)
    upd.set("header", record)
    upd.set("size", measured["size"])
    upd.set("rangeBytes", RANGE_BYTES)
    upd.set("rangeSha256", measured["rangeSha256"])
    upd.set("finalizedBy", actor.sub)
    upd.set("finalizedAtMs", deps.now_ms())
    upd.eq("status", CATALOG_PENDING)
    for f in CHECKED_FIELDS:
        upd.eq(f, row[f])
    transitions._apply(deps.catalog, {"packageId": package_id, "version": version}, upd)
    return record


# ── internals ────────────────────────────────────────────────────────────────


def _measure_artifact(deps: OtaDeps, key: str) -> dict:
    """Size, SHA-256 and per-RANGE_BYTES SHA-256 list of the stored object, read from S3 (never from the body).
    Refused when unreadable, empty, above MAX_ARTIFACT_BYTES, or when the bytes contain BENCH_AGENT_MARKER
    (``BENCH_AGENT_ARTIFACT``; found across chunk boundaries too)."""
    if deps.read_artifact is None:
        raise CatalogRefused("ARTIFACT_UNAVAILABLE", "no artifact reader configured")
    whole, rng = hashlib.sha256(), hashlib.sha256()
    size, in_range, ranges = 0, 0, []
    carry = b""                                       # the last len(marker) - 1 bytes seen, for a split marker
    for chunk in deps.read_artifact(key):
        window = carry + bytes(chunk)
        if BENCH_AGENT_MARKER in window:
            raise CatalogRefused("BENCH_AGENT_ARTIFACT",
                                 "artifact contains a bench-flavour agent marker; only fleet builds can be released")
        carry = window[-(len(BENCH_AGENT_MARKER) - 1):]
        view = memoryview(chunk)
        while view:
            take = view[:RANGE_BYTES - in_range]
            whole.update(take)
            rng.update(take)
            size += len(take)
            in_range += len(take)
            view = view[len(take):]
            if in_range == RANGE_BYTES:
                ranges.append(rng.hexdigest())
                rng, in_range = hashlib.sha256(), 0
        if size > MAX_ARTIFACT_BYTES:
            raise CatalogRefused("ARTIFACT_TOO_LARGE", f"artifact exceeds {MAX_ARTIFACT_BYTES} bytes")
    if in_range:
        ranges.append(rng.hexdigest())
    if size == 0:
        raise CatalogRefused("ARTIFACT_EMPTY", "stored artifact is empty")
    return {"size": size, "sha256": whole.hexdigest(), "rangeSha256": ranges}


def _segment(value, name: str) -> str:
    value = check_ascii_id(value, name)
    if not _SEGMENT_RE.match(value):
        raise CatalogRefused("INVALID_ID", f"{name} must be letters, digits, '.', '_' or '-' (one key segment)")
    return value


def _uint(value, name: str, limit: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= limit:
        raise CatalogRefused("INVALID_BODY", f"{name} must be an integer in 0..{limit}")
    return value


def _header_spec(body: dict) -> dict:
    """The artifact digest and software-header fields a body states, validated to the header's limits."""
    missing = [f for f in CHECKED_FIELDS if f not in body]
    if missing:
        raise CatalogRefused("INVALID_BODY", f"missing fields: {', '.join(missing)}")
    for f in ("sha256", "headerDigest"):
        if not isinstance(body[f], str) or not _HEX64_RE.match(body[f]):
            raise CatalogRefused("INVALID_BODY", f"{f} must be 64 lowercase hex characters")
    hw_ids, ranges = body["hardwareIds"], body["addressRanges"]
    if (not isinstance(hw_ids, list) or len(hw_ids) > 4
            or not all(isinstance(h, str) and h and len(h.encode("ascii", "replace")) <= 32 and h.isascii()
                       for h in hw_ids)):
        raise CatalogRefused("INVALID_BODY", "hardwareIds must be at most 4 ASCII strings of 1..32 bytes")
    if not isinstance(ranges, list) or len(ranges) > 8 or not all(isinstance(r, dict) for r in ranges):
        raise CatalogRefused("INVALID_BODY", "addressRanges must be at most 8 objects")
    return {"sha256": body["sha256"], "headerDigest": body["headerDigest"],
            "blockId": _uint(body["blockId"], "blockId", _U16),
            "rollbackCounter": _uint(body["rollbackCounter"], "rollbackCounter", _U32),
            "hardwareIds": list(hw_ids),
            "addressRanges": [{"addr": _uint(r.get("addr"), "addr", _U32), "len": _uint(r.get("len"), "len", _U32)}
                              for r in ranges]}


def _reraise(e: ClientError, message: str):
    if e.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
        raise CatalogRefused("CONDITION_FAILED", message) from None
    raise e
