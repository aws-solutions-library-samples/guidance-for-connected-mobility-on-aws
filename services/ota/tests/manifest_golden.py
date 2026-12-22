# SPDX-License-Identifier: Apache-2.0
"""Inputs of the shared golden signed manifest (D9, D31; SDV ``edge/ota-extension/test/fixtures/manifest_golden.json``).

``build()`` runs the real ``transitions._sign_release`` over fixed rows. The car's parser test reads the same bytes
from the SDV fixture, so a field the CMS stops emitting, renames or retypes fails one side or the other.

Regenerate the fixture (new throwaway P-256 key each run; the private key is never written):

    deployment/.venv/bin/python -m services.ota.tests.manifest_golden <SDV>/edge/ota-extension/test/fixtures/manifest_golden.json

then update ``GOLDEN_MANIFEST_SHA256`` in ``test_manifest_golden.py`` in the same commit.
"""
from __future__ import annotations

import copy
import hashlib
import json
import sys
from decimal import Decimal
from pathlib import Path

from services.ota import transitions
from services.ota.deps import OtaDeps

CHANNEL = "PROD"
BUNDLE_VERSION = "5.0.0"
ARTIFACT_HOST = "cms-staging-ota-artifacts-us-west-2-123456789012.s3.us-west-2.amazonaws.com"
RANGE = 4 * 1024 * 1024

BUNDLE_ROW = {
    "bundleId": "meridian-m1-5.0.0", "version": "5.0.0-rc", "status": "PROD_REQUESTED", "model": "meridian-m1",
    "installOrder": ["BMS", "ZCU_FRONT"], "rollbackPolicy": "bundle",
    "targets": [
        {"targetId": "BMS", "fromVersion": "2.0.0", "toVersion": "2.1.0"},
        {"targetId": "ZCU_FRONT", "fromVersion": "1.3.0", "toVersion": "1.4.0"},
    ],
}


def _ranges(seed: str, n: int) -> list[str]:
    return [hashlib.sha256(f"{seed}-range-{i}".encode()).hexdigest() for i in range(n)]


# Numbers as Decimal, as DynamoDB returns them.
CATALOG_ROWS = [
    {"packageId": "BMS", "version": "2.1.0", "status": "FINAL", "model": "meridian-m1", "bankLayout": "single",
     "artifactKey": "ota/artifacts/meridian-m1/BMS/2.1.0/BMS-2.1.0.bin",
     "sha256": hashlib.sha256(b"BMS-2.1.0").hexdigest(), "headerDigest": hashlib.sha256(b"BMS-data").hexdigest(),
     "blockId": Decimal(1), "rollbackCounter": Decimal(3), "hardwareIds": ["HW-BMS-A", "HW-BMS-B"],
     "addressRanges": [{"addr": Decimal(0x08020000), "len": Decimal(0x40000)}],
     "size": Decimal(2 * RANGE + 17), "rangeBytes": Decimal(RANGE), "rangeSha256": _ranges("BMS", 3)},
    {"packageId": "ZCU_FRONT", "version": "1.4.0", "status": "FINAL", "model": "meridian-m1", "bankLayout": "dual",
     "artifactKey": "ota/artifacts/meridian-m1/ZCU_FRONT/1.4.0/ZCU_FRONT-1.4.0.bin",
     "sha256": hashlib.sha256(b"ZCU_FRONT-1.4.0").hexdigest(),
     "headerDigest": hashlib.sha256(b"ZCU-data").hexdigest(),
     "blockId": Decimal(2), "rollbackCounter": Decimal(7), "hardwareIds": ["HW-ZCU-F"],
     "addressRanges": [{"addr": Decimal(0x00100000), "len": Decimal(0x80000)}],
     "size": Decimal(RANGE), "rangeBytes": Decimal(RANGE), "rangeSha256": _ranges("ZCU_FRONT", 1)},
    # BMS is single-bank: the release keeps its fromVersion (2.0.0) image as the rollback artifact.
    {"packageId": "BMS", "version": "2.0.0", "status": "FINAL", "model": "meridian-m1", "bankLayout": "single",
     "artifactKey": "ota/artifacts/meridian-m1/BMS/2.0.0/BMS-2.0.0.bin",
     "sha256": hashlib.sha256(b"BMS-2.0.0").hexdigest(), "headerDigest": hashlib.sha256(b"BMS-data-2.0.0").hexdigest(),
     "blockId": Decimal(1), "rollbackCounter": Decimal(3), "hardwareIds": ["HW-BMS-A", "HW-BMS-B"],
     "addressRanges": [{"addr": Decimal(0x08020000), "len": Decimal(0x40000)}],
     "size": Decimal(2 * RANGE), "rangeBytes": Decimal(RANGE), "rangeSha256": _ranges("BMS-2.0.0", 2)},
]


class _Catalog:
    def get_item(self, *, Key: dict, ConsistentRead: bool = False) -> dict:  # noqa: N803
        for r in CATALOG_ROWS:
            if (r["packageId"], r["version"]) == (Key["packageId"], Key["version"]):
                return {"Item": copy.deepcopy(r)}
        return {}


class _Signer:
    def __init__(self, sign):
        self._sign = sign

    def sign(self, message: bytes) -> bytes:
        return self._sign(message)


def _no_authorization(message: bytes) -> bytes:
    raise AssertionError("a release must not be signed with the wave-authorization key")


def build(sign=lambda m: b"") -> dict:
    """The real ``_sign_release`` output for the golden rows (PROD, as ``approve_promotion`` signs it)."""
    deps = OtaDeps(catalog=_Catalog(), bundles=None, campaigns=None, vehicle_status=None, signer=_Signer(sign),
                   authorization_signer=_Signer(_no_authorization), control=None, assignments=None, gate_config={}, runner_client_id="", bench_thing_members=set,
                   now_ms=lambda: 0, artifact_host=ARTIFACT_HOST)
    return transitions._sign_release(deps, copy.deepcopy(BUNDLE_ROW), CHANNEL, bundle_version=BUNDLE_VERSION)


def expected_fields(manifest_bytes: bytes) -> dict:
    return json.loads(manifest_bytes)


def _write(path: Path) -> None:
    from cryptography.hazmat.primitives import hashes, serialization  # noqa: PLC0415
    from cryptography.hazmat.primitives.asymmetric import ec  # noqa: PLC0415

    key = ec.generate_private_key(ec.SECP256R1())
    release = build()
    body = release["manifestBytes"]
    sig = key.sign(body, ec.ECDSA(hashes.SHA256()))
    spki = key.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    doc = {
        "description": "Bundle manifest exactly as the CMS OTA API's _sign_release emits it (PROD), signed with a "
                       "throwaway P-256 test key (ECDSA SHA-256 over the raw bytes, DER signature, as KMS "
                       "ECDSA_SHA_256 with MessageType DIGEST produces). Generated by CMS "
                       "services/ota/tests/manifest_golden.py; checked by CMS test_manifest_golden.py and by "
                       "test/verify/manifest_parser_golden_test.cpp.",
        "manifestUtf8": body.decode("utf-8"),
        "manifestSha256": release["manifestSha256"],
        "signatureDer": sig.hex(),
        "publicKeySpkiDer": spki.hex(),
        "headerSha256": {h["targetId"]: h["headerSha256"] for h in release["headers"]},
        "rollbackHeaderSha256": {h["targetId"]: h["headerSha256"] for h in release["rollbackHeaders"]},
        "requiredTopLevel": ["bundleId", "bundleVersion", "model", "channel", "targets", "installOrder",
                             "rollbackPolicy", "artifactHost", "artifacts", "rollbackArtifacts"],
        "requiredTarget": ["targetId", "hardwareIds", "fromVersion", "toVersion"],
        "requiredArtifact": ["targetId", "artifactKey", "size", "sha256", "rangeBytes", "rangeSha256",
                             "headerSha256"],
        "requiredRollbackArtifact": ["targetId", "artifactKey", "size", "sha256", "rangeBytes", "rangeSha256",
                                     "headerSha256", "version"],
    }
    path.write_text(json.dumps(doc, indent=2, sort_keys=True) + "\n", encoding="utf-8")


if __name__ == "__main__":
    _write(Path(sys.argv[1]))
