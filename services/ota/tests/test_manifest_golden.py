# SPDX-License-Identifier: Apache-2.0
"""D9, D31: the signed bundle manifest matches the car's parser (SDV ``src/verify/manifest_parser.cpp``).

The manifest digest is pinned here so these tests always run. When the SDV repo is a sibling checkout (or
``SDV_REPO_PATH`` is set), the extra tests check the shared fixture's bytes, digest and signature.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, utils

from services.ota import api
from services.ota.tests import manifest_golden as g

# SHA-256 of the golden manifest bytes; equal to the SDV fixture's manifestSha256. Update together with a
# regenerated fixture, never alone.
GOLDEN_MANIFEST_SHA256 = "24d9d6aade9228ac86847dec5a80b751c13d3ed3bf56c0acda23139bebb44e48"

_WORKTREE = Path(__file__).resolve().parents[3]
_SDV = Path(os.environ.get("SDV_REPO_PATH") or _WORKTREE.parent / "guidance-for-software-defined-vehicles-on-aws")
_FIXTURE = _SDV / "edge" / "ota-extension" / "test" / "fixtures" / "manifest_golden.json"
_PARSER = _SDV / "edge" / "ota-extension" / "src" / "verify" / "manifest_parser.cpp"
_needs_sibling = pytest.mark.skipif(not (_FIXTURE.is_file() and _PARSER.is_file()),
                                    reason=f"SDV repo not found at {_SDV}")

_HEX64 = set("0123456789abcdef")


def _hex64(v) -> bool:
    return isinstance(v, str) and len(v) == 64 and set(v) <= _HEX64


# ── always run ──


def test_golden_manifest_bytes_are_pinned():
    release = g.build()
    assert release["manifestSha256"] == hashlib.sha256(release["manifestBytes"]).hexdigest() == GOLDEN_MANIFEST_SHA256


def test_manifest_carries_every_field_the_car_parser_requires():
    """The parser's rules restated (strings non-empty, integers as integer tokens, digests 32-byte hex, ranges
    cover size, installOrder a permutation). The sibling test checks the parser source names the same keys."""
    m = json.loads(g.build()["manifestBytes"])
    for k in ("bundleId", "bundleVersion", "model", "artifactHost"):
        assert isinstance(m[k], str) and m[k], k
    assert m["channel"] == "PROD" and m["rollbackPolicy"] in ("perTarget", "bundle")
    ids = [t["targetId"] for t in m["targets"]]
    assert len(set(ids)) == len(ids) and sorted(m["installOrder"]) == sorted(ids) and len(m["installOrder"]) == len(ids)
    for t in m["targets"]:
        assert all(isinstance(t[k], str) and t[k] for k in ("targetId", "fromVersion", "toVersion"))
        assert t["hardwareIds"] and all(isinstance(h, str) and h for h in t["hardwareIds"])
    for a in m["artifacts"]:
        assert a["targetId"] in ids and isinstance(a["artifactKey"], str) and a["artifactKey"]
        assert type(a["size"]) is int and a["size"] > 0 and type(a["rangeBytes"]) is int and a["rangeBytes"] > 0
        assert len(a["rangeSha256"]) == -(-a["size"] // a["rangeBytes"])
        assert all(_hex64(x) for x in [a["sha256"], a["headerSha256"], *a["rangeSha256"]])
    assert m["artifactHost"] == g.ARTIFACT_HOST and m["installOrder"] == g.BUNDLE_ROW["installOrder"]
    # Rollback images (review W4 option A): one per single-bank target, the fromVersion image.
    from_versions = {t["targetId"]: t["fromVersion"] for t in m["targets"]}
    rb = m["rollbackArtifacts"]
    assert [r["targetId"] for r in rb] == ["BMS"]                      # BMS single-bank, ZCU_FRONT dual
    keys = [a["artifactKey"] for a in m["artifacts"]] + [r["artifactKey"] for r in rb]
    assert len(set(keys)) == len(keys)
    for r in rb:
        assert r["version"] == from_versions[r["targetId"]] and f"/{r['version']}/" in r["artifactKey"]
        assert type(r["size"]) is int and r["size"] > 0 and type(r["rangeBytes"]) is int and r["rangeBytes"] > 0
        assert len(r["rangeSha256"]) == -(-r["size"] // r["rangeBytes"])
        assert all(_hex64(x) for x in [r["sha256"], r["headerSha256"], *r["rangeSha256"]])


def test_manifest_header_digests_are_the_signed_headers():
    release = g.build()
    listed = {a["targetId"]: a["headerSha256"] for a in json.loads(release["manifestBytes"])["artifacts"]}
    assert listed == {h["targetId"]: hashlib.sha256(h["headerBytes"]).hexdigest() for h in release["headers"]}
    rb = {r["targetId"]: r["headerSha256"] for r in json.loads(release["manifestBytes"])["rollbackArtifacts"]}
    assert rb == {h["targetId"]: hashlib.sha256(h["headerBytes"]).hexdigest() for h in release["rollbackHeaders"]}
    assert rb and set(rb).isdisjoint({hashlib.sha256(h["headerBytes"]).hexdigest() for h in release["headers"]})


def test_kms_sign_uses_digest_mode_for_a_manifest_over_4096_bytes():
    """KMS RAW messages are limited to 4,096 bytes; the signer sends SHA-256(message) as a DIGEST, and that
    signature verifies over the raw bytes (what the car checks)."""
    key = ec.generate_private_key(ec.SECP256R1())
    calls = []

    class _Kms:
        def sign(self, **kw):
            calls.append(kw)
            return {"Signature": key.sign(kw["Message"], ec.ECDSA(utils.Prehashed(hashes.SHA256())))}

    message = b"{" + b"x" * 5000 + b"}"
    sig = api.kms_sign(_Kms(), "alias/ota", message)
    assert calls == [{"KeyId": "alias/ota", "Message": hashlib.sha256(message).digest(), "MessageType": "DIGEST",
                      "SigningAlgorithm": "ECDSA_SHA_256"}]
    key.public_key().verify(sig, message, ec.ECDSA(hashes.SHA256()))     # raises if not


def test_artifact_host_is_the_virtual_hosted_bucket_host():
    assert api.artifact_host("cms-staging-ota-artifacts-us-west-2-1", "us-west-2") == \
        "cms-staging-ota-artifacts-us-west-2-1.s3.us-west-2.amazonaws.com"
    with pytest.raises(RuntimeError):
        api.artifact_host("", "us-west-2")


# ── against the SDV checkout ──


@pytest.fixture(scope="module")
def fixture() -> dict:
    return json.loads(_FIXTURE.read_text(encoding="utf-8"))


@_needs_sibling
def test_fixture_bytes_equal_what_sign_release_emits(fixture):
    body = fixture["manifestUtf8"].encode("utf-8")
    assert body == g.build()["manifestBytes"]
    assert fixture["manifestSha256"] == hashlib.sha256(body).hexdigest() == GOLDEN_MANIFEST_SHA256
    assert fixture["headerSha256"] == {h["targetId"]: h["headerSha256"] for h in g.build()["headers"]}
    assert fixture["rollbackHeaderSha256"] == {h["targetId"]: h["headerSha256"] for h in g.build()["rollbackHeaders"]}


@_needs_sibling
def test_fixture_signature_verifies_over_the_raw_bytes(fixture):
    pub = serialization.load_der_public_key(bytes.fromhex(fixture["publicKeySpkiDer"]))
    assert isinstance(pub, ec.EllipticCurvePublicKey) and pub.curve.name == "secp256r1"
    pub.verify(bytes.fromhex(fixture["signatureDer"]), fixture["manifestUtf8"].encode("utf-8"),
               ec.ECDSA(hashes.SHA256()))


@_needs_sibling
def test_parser_source_requires_the_keys_the_fixture_lists(fixture):
    """Every key the fixture says is required appears as a quoted key in the parser, and the manifest has it."""
    src = _PARSER.read_text(encoding="utf-8")
    m = json.loads(fixture["manifestUtf8"])
    for group, objs in (("requiredTopLevel", [m]), ("requiredTarget", m["targets"]),
                        ("requiredArtifact", m["artifacts"]),
                        ("requiredRollbackArtifact", m["rollbackArtifacts"])):
        for k in fixture[group]:
            assert f'"{k}"' in src, f"parser does not read {k!r}"
            assert all(k in o for o in objs), f"manifest lacks {k!r} ({group})"
