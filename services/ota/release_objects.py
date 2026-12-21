# SPDX-License-Identifier: Apache-2.0
"""Publish a signed channel release to the artifact bucket, where the car fetches it.

Layout (decisions.md 2026-12-11 "S3 layout", headers per the architect amendment), with
``R = ota/artifacts/<model>/bundles/<bundleId>/<bundleVersion>/<CHANNEL>``:

    R/headers/<targetId>.header.bin   headerBytes      (the header carries the channel byte, so it lives under R)
    R/headers/<targetId>.header.sig   signatureDer
    R/rollback/<targetId>.header.bin  rollbackHeaders[].headerBytes (single-bank targets' fromVersion image)
    R/rollback/<targetId>.header.sig  rollbackHeaders[].signatureDer
    R/manifest.json.sig               manifestSignature (DER, as the signer returned it)
    R/manifest.json                   manifestBytes     (written last: a reader that finds it finds the rest)

Rollback headers (decisions.md 2026-12-12 13:55Z) live in their own folder, so no targetId collides with an
install header name; ``rollbackHeaders`` is always present on a stored release (``[]`` when no target is single-bank).

Objects come only from the release stored on the bundle row; nothing is re-signed, so a retry writes the same
bytes. Every object is write-once (``PutObject`` with ``IfNoneMatch="*"``); an existing object counts as
written only if its bytes equal ours.
"""
from __future__ import annotations

import hashlib
import re
from typing import Callable

from botocore.exceptions import ClientError

from services.ota.approvals import OtaRefused
from services.ota.deps import OtaDeps

ARTIFACT_PREFIX = "ota/artifacts"
CHANNELS = ("DEV", "QA", "PROD")
_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")   # one S3 key segment: no "/", no leading "."
_OCTET = "application/octet-stream"
_JSON = "application/json"


class ReleaseRefused(OtaRefused):
    pass


def _segment(value, name: str) -> str:
    if not isinstance(value, str) or not _SEGMENT_RE.match(value):
        raise ReleaseRefused("INVALID_RELEASE", f"{name} is not a single S3 key segment")
    return value


def channel_bundle_version(row_version: str, channel: str) -> str:
    """The manifest's ``bundleVersion``: the row version for DEV/QA, the row version without ``-rc`` for PROD."""
    return row_version.removesuffix("-rc") if channel == "PROD" else row_version


def release_prefix(model: str, bundle_id: str, bundle_version: str, channel: str) -> str:
    if channel not in CHANNELS:
        raise ReleaseRefused("INVALID_CHANNEL", f"channel {channel!r} is not DEV, QA or PROD")
    return "/".join((ARTIFACT_PREFIX, _segment(model, "model"), "bundles", _segment(bundle_id, "bundleId"),
                     _segment(bundle_version, "bundleVersion"), channel))


def manifest_key(model: str, bundle_id: str, bundle_version: str, channel: str) -> str:
    return release_prefix(model, bundle_id, bundle_version, channel) + "/manifest.json"


def _bytes(value, name: str) -> bytes:
    """DynamoDB returns binary attributes as ``boto3.dynamodb.types.Binary``; the fakes store ``bytes``."""
    if isinstance(value, (bytes, bytearray)):
        out = bytes(value)
    elif isinstance(getattr(value, "value", None), (bytes, bytearray)):
        out = bytes(value.value)
    else:
        raise ReleaseRefused("INVALID_RELEASE", f"stored release has no {name}")
    if not out:
        raise ReleaseRefused("INVALID_RELEASE", f"stored release {name} is empty")
    return out


def release_objects(bundle_row: dict, channel: str) -> list[tuple[str, bytes, str]]:
    """``[(key, body, content type)]`` in write order, from the stored release; refuses before returning anything
    if the release is missing or its ``manifestKey`` is not the row's prefix."""
    release = (bundle_row.get("signedReleases") or {}).get(channel)
    if not isinstance(release, dict):
        raise ReleaseRefused("RELEASE_NOT_FOUND", f"bundle has no signed {channel} release")
    if not isinstance(bundle_row.get("version"), str):
        raise ReleaseRefused("INVALID_RELEASE", "bundle row has no version")
    key = manifest_key(bundle_row.get("model"), bundle_row.get("bundleId"),
                       channel_bundle_version(bundle_row["version"], channel), channel)
    if release.get("manifestKey") != key:
        raise ReleaseRefused("RELEASE_MISMATCH", "stored manifestKey is not the release's prefix")
    prefix = key.removesuffix("/manifest.json")
    manifest = _bytes(release.get("manifestBytes"), "manifestBytes")
    if hashlib.sha256(manifest).hexdigest() != release.get("manifestSha256"):
        raise ReleaseRefused("INVALID_RELEASE", "stored manifestBytes do not match manifestSha256")
    signature = _bytes(release.get("manifestSignature"), "manifestSignature")
    headers = release.get("headers")
    if not isinstance(headers, list) or not headers or not all(isinstance(h, dict) for h in headers):
        raise ReleaseRefused("INVALID_RELEASE", "stored release has no headers")
    rollback = release.get("rollbackHeaders")
    if not isinstance(rollback, list) or not all(isinstance(h, dict) for h in rollback):
        raise ReleaseRefused("INVALID_RELEASE", "stored release has no rollbackHeaders list")
    out = _header_objects(f"{prefix}/headers", headers, "header")
    out += _header_objects(f"{prefix}/rollback", rollback, "rollback header")
    out.append((f"{key}.sig", signature, _OCTET))
    out.append((key, manifest, _JSON))
    return out


def _header_objects(folder: str, headers: list[dict], what: str) -> list[tuple[str, bytes, str]]:
    out, seen = [], set()
    for h in headers:
        target = _segment(h.get("targetId"), "targetId")
        if target in seen:
            raise ReleaseRefused("INVALID_RELEASE", f"stored release lists {what} {target} twice")
        seen.add(target)
        header = _bytes(h.get("headerBytes"), "headerBytes")
        if hashlib.sha256(header).hexdigest() != h.get("headerSha256"):
            raise ReleaseRefused("INVALID_RELEASE", f"stored {what} {target} does not match its headerSha256")
        out.append((f"{folder}/{target}.header.bin", header, _OCTET))
        out.append((f"{folder}/{target}.header.sig", _bytes(h.get("signatureDer"), "signatureDer"), _OCTET))
    return out


def publish_release_objects(deps: OtaDeps, bundle_row: dict, channel: str) -> str:
    """Write the stored *channel* release's objects (headers, rollback headers, manifest signature, manifest last);
    returns the manifest key. Refuses (``NO_OBJECT_STORE``) with nothing written when no object store is configured."""
    if deps.put_object_once is None:
        raise ReleaseRefused("NO_OBJECT_STORE", "no object store configured")
    objects = release_objects(bundle_row, channel)
    for key, body, content_type in objects:
        deps.put_object_once(key, body, content_type)
    return objects[-1][0]


def s3_put_object_once(s3, bucket: str) -> Callable[[str, bytes, str], None]:
    """``OtaDeps.put_object_once`` over an S3 client: ``PutObject`` with ``IfNoneMatch="*"``. A 412
    ``PreconditionFailed`` is success only if the existing object's bytes equal *body*; otherwise
    ``RELEASE_OBJECT_CONFLICT``. Any other error propagates."""
    if not bucket:
        raise RuntimeError("object store needs a bucket")

    def put(key: str, body: bytes, content_type: str) -> None:
        try:
            s3.put_object(Bucket=bucket, Key=key, Body=body, ContentType=content_type, IfNoneMatch="*")
            return
        except ClientError as e:
            err = e.response.get("Error", {}).get("Code")
            status = e.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
            if err != "PreconditionFailed" and status != 412:
                raise
        existing = s3.get_object(Bucket=bucket, Key=key)["Body"].read()
        if existing != body:
            raise ReleaseRefused("RELEASE_OBJECT_CONFLICT", f"{key} already exists with different bytes")

    return put
