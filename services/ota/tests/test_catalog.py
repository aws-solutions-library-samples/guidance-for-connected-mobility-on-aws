# SPDX-License-Identifier: Apache-2.0
"""sw-catalog register/finalize: PENDING row, upload target, digest and header checks, KMS sign, PENDING -> FINAL."""
from __future__ import annotations

import hashlib

import pytest

from services.ota import catalog as c
from services.ota.approvals import OtaRefused
from services.ota.tests.fakes import signed_messages
from services.ota.tests.fakes import (
    OPERATOR_A,
    RELEASE_A,
    RUNNER,
    artifacts_of,
    decode_signed,
)

PKG, VER, MODEL = "BMS", "2.2.0", "meridian-m1"
# Two full 4 MiB ranges and a 17-byte tail; every range differs so a misplaced boundary changes a digest.
ARTIFACT = b"".join(bytes([i]) * c.RANGE_BYTES for i in (1, 2)) + b"tail-of-artifact!"
SHA = hashlib.sha256(ARTIFACT).hexdigest()
RANGES = [hashlib.sha256(ARTIFACT[o:o + c.RANGE_BYTES]).hexdigest() for o in range(0, len(ARTIFACT), c.RANGE_BYTES)]


def _body(**over) -> dict:
    body = {"model": MODEL, "bankLayout": "dual", "sha256": SHA, "headerDigest": "41" * 32, "blockId": 1, "rollbackCounter": 4,
            "hardwareIds": ["HW-BMS-A"], "addressRanges": [{"addr": 0x08020000, "len": 0x40000}]}
    body.update(over)
    return body


def _finalize_body(**over) -> dict:
    body = _body(**over)
    body.pop("model")
    return body


def _registered(deps, data: bytes = ARTIFACT) -> dict:
    out = c.register_version(deps, RELEASE_A, PKG, VER, _body())
    artifacts_of(deps).put(out["artifactKey"], data)     # the presigned upload
    return out


# ── register ─────────────────────────────────────────────────────────────────


def test_register_writes_pending_row_and_returns_upload_target(deps):
    out = _registered(deps)
    assert out["artifactKey"].startswith(f"ota/artifacts/{MODEL}/{PKG}/{VER}/")
    assert out["upload"]["headers"]["x-amz-checksum-sha256"] == SHA, "upload must be bound to the registered digest"
    row = deps.catalog.item(packageId=PKG, version=VER)
    assert row["status"] == c.CATALOG_PENDING and row["sha256"] == SHA and row["artifactKey"] == out["artifactKey"]
    assert "attribute_not_exists" in deps.catalog.writes[-1]["ConditionExpression"]
    assert signed_messages(deps) == []


def test_register_twice_refused(deps):
    _registered(deps)
    with pytest.raises(OtaRefused) as e:
        _registered(deps)
    assert e.value.code == "CONDITION_FAILED"


def test_register_does_not_overwrite_a_final_row(deps):
    # The fixture seeds FINAL BMS 2.1.0.
    with pytest.raises(OtaRefused):
        c.register_version(deps, RELEASE_A, PKG, "2.1.0", _body())
    assert deps.catalog.item(packageId=PKG, version="2.1.0")["status"] == "FINAL"


@pytest.mark.parametrize("pkg,ver,body", [
    ("BMS/../x", VER, _body()),                 # key traversal
    ("BMS", "2.2", _body()),                    # not MAJOR.MINOR.PATCH
    ("B" * 65, VER, _body()),                   # D31 64-byte bound
    (PKG, VER, _body(model="a/b")),
    (PKG, VER, _body(sha256="XY" * 32)),
    (PKG, VER, _body(blockId=-1)),
    (PKG, VER, _body(rollbackCounter=True)),
    (PKG, VER, _body(hardwareIds=["x"] * 5)),
])
def test_register_refuses_bad_input_and_writes_nothing(deps, pkg, ver, body):
    before = len(deps.catalog.writes)
    with pytest.raises(OtaRefused):
        c.register_version(deps, RELEASE_A, pkg, ver, body)
    assert len(deps.catalog.writes) == before


@pytest.mark.parametrize("actor", [OPERATOR_A, RUNNER])
def test_register_requires_release_manager_user(deps, actor):
    with pytest.raises(OtaRefused):
        c.register_version(deps, actor, PKG, VER, _body())
    assert deps.catalog.item(packageId=PKG, version=VER) is None


def test_register_without_presigner_refused_before_write(deps):
    deps.presign_upload = None
    with pytest.raises(OtaRefused) as e:
        _registered(deps)
    assert e.value.code == "UPLOAD_UNAVAILABLE"
    assert deps.catalog.item(packageId=PKG, version=VER) is None


# ── finalize ─────────────────────────────────────────────────────────────────


def test_finalize_signs_nothing_and_moves_to_final(deps):
    """D26 C1.1 (review G5 ota-api): finalize makes zero ``signer.sign`` calls; the encoded DEV header is kept."""
    _registered(deps)
    rec = c.finalize_version(deps, RELEASE_A, PKG, VER, _finalize_body())
    assert signed_messages(deps) == []
    assert "signatureDer" not in rec
    header = rec["headerBytes"]
    assert decode_signed(header)["kind"] == "header" and decode_signed(header)["channel"] == "DEV"
    assert int.from_bytes(header[6:8], "big") == 1                       # blockId
    assert int.from_bytes(header[8:12], "big") == 2_002_000              # softwareVersion 2.2.0
    assert int.from_bytes(header[12:16], "big") == 4                     # rollbackCounter
    assert header[-32:] == bytes.fromhex("41" * 32)                       # headerDigest
    row = deps.catalog.item(packageId=PKG, version=VER)
    assert row["status"] == c.CATALOG_FINAL
    assert row["header"]["headerSha256"] == hashlib.sha256(header).hexdigest() == rec["headerSha256"]
    assert "#" in deps.catalog.writes[-1]["ConditionExpression"]
    # Size and range digests come from the stored object (the manifest's size/rangeBytes/rangeSha256).
    assert (row["size"], row["rangeBytes"], row["rangeSha256"]) == (len(ARTIFACT), c.RANGE_BYTES, RANGES)
    assert len(RANGES) == 3 and artifacts_of(deps).reads == [row["artifactKey"]]


def test_finalize_artifact_of_exactly_one_range_has_one_digest(deps):
    data = b"\x5a" * c.RANGE_BYTES
    out = c.register_version(deps, RELEASE_A, PKG, VER, _body(sha256=hashlib.sha256(data).hexdigest()))
    artifacts_of(deps).put(out["artifactKey"], data)
    c.finalize_version(deps, RELEASE_A, PKG, VER, _finalize_body(sha256=hashlib.sha256(data).hexdigest()))
    row = deps.catalog.item(packageId=PKG, version=VER)
    assert row["size"] == c.RANGE_BYTES and row["rangeSha256"] == [hashlib.sha256(data).hexdigest()]


def test_finalize_refuses_stored_object_differing_from_registered_digest(deps):
    _registered(deps, data=ARTIFACT[:-1] + b"?")     # body reports the registered digest; the object is different
    with pytest.raises(OtaRefused) as e:
        c.finalize_version(deps, RELEASE_A, PKG, VER, _finalize_body())
    assert e.value.code == "DIGEST_MISMATCH"
    assert signed_messages(deps) == []
    assert deps.catalog.item(packageId=PKG, version=VER)["status"] == c.CATALOG_PENDING


@pytest.mark.parametrize("data,code", [(b"", "ARTIFACT_EMPTY"), (None, "ARTIFACT_TOO_LARGE")])
def test_finalize_refuses_empty_or_oversized_artifact(deps, monkeypatch, data, code):
    if data is None:
        monkeypatch.setattr(c, "MAX_ARTIFACT_BYTES", c.RANGE_BYTES)
        data = ARTIFACT
    _registered(deps, data=data)
    with pytest.raises(OtaRefused) as e:
        c.finalize_version(deps, RELEASE_A, PKG, VER, _finalize_body())
    assert e.value.code == code
    assert signed_messages(deps) == []
    assert deps.catalog.item(packageId=PKG, version=VER)["status"] == c.CATALOG_PENDING


def test_finalize_without_artifact_reader_refused(deps):
    _registered(deps)
    deps.read_artifact = None
    with pytest.raises(OtaRefused) as e:
        c.finalize_version(deps, RELEASE_A, PKG, VER, _finalize_body())
    assert e.value.code == "ARTIFACT_UNAVAILABLE"
    assert signed_messages(deps) == []


def test_finalize_refuses_digest_mismatch_signs_nothing(deps):
    _registered(deps)
    with pytest.raises(OtaRefused) as e:
        c.finalize_version(deps, RELEASE_A, PKG, VER, _finalize_body(sha256="32" * 32))
    assert e.value.code == "DIGEST_MISMATCH"
    assert signed_messages(deps) == []
    assert deps.catalog.item(packageId=PKG, version=VER)["status"] == c.CATALOG_PENDING


@pytest.mark.parametrize("field,value", [
    ("headerDigest", "42" * 32), ("blockId", 2), ("rollbackCounter", 3), ("hardwareIds", ["HW-BMS-B"]),
    ("addressRanges", [{"addr": 0x08020000, "len": 0x20000}]),
])
def test_finalize_refuses_header_field_mismatch_signs_nothing(deps, field, value):
    _registered(deps)
    with pytest.raises(OtaRefused) as e:
        c.finalize_version(deps, RELEASE_A, PKG, VER, _finalize_body(**{field: value}))
    assert e.value.code == "HEADER_MISMATCH"
    assert signed_messages(deps) == []
    assert deps.catalog.item(packageId=PKG, version=VER)["status"] == c.CATALOG_PENDING


def test_finalize_unregistered_refused(deps):
    with pytest.raises(OtaRefused) as e:
        c.finalize_version(deps, RELEASE_A, PKG, VER, _finalize_body())
    assert e.value.code == "NOT_FOUND"
    assert signed_messages(deps) == []


def test_finalize_twice_refused(deps):
    _registered(deps)
    c.finalize_version(deps, RELEASE_A, PKG, VER, _finalize_body())
    with pytest.raises(OtaRefused) as e:
        c.finalize_version(deps, RELEASE_A, PKG, VER, _finalize_body())
    assert e.value.code == "ILLEGAL_TRANSITION"
    assert signed_messages(deps) == []   # finalize signs nothing (D26 C1.1, brief F4c MUST 2)


def test_finalize_race_refused_by_conditional_write(deps):
    _registered(deps)
    deps.catalog.force_condition_failure = True
    with pytest.raises(OtaRefused) as e:
        c.finalize_version(deps, RELEASE_A, PKG, VER, _finalize_body())
    assert e.value.code == "CONDITION_FAILED"
    assert deps.catalog.item(packageId=PKG, version=VER)["status"] == c.CATALOG_PENDING


def test_finalize_requires_release_manager_user(deps):
    _registered(deps)
    with pytest.raises(OtaRefused):
        c.finalize_version(deps, OPERATOR_A, PKG, VER, _finalize_body())
    assert signed_messages(deps) == []


# ── bench-flavour agent marker (SDV prompt 273 W2, security p273 c1 S2 (b); prompt 293) ──────────────────────


BENCH = b"meridian-ota-agent-flavour=bench"
FLEET = b"meridian-ota-agent-flavour=fleet"


def _register_data(deps, data: bytes) -> None:
    sha = hashlib.sha256(data).hexdigest()
    out = c.register_version(deps, RELEASE_A, PKG, VER, _body(sha256=sha))
    artifacts_of(deps).put(out["artifactKey"], data)


def _finalize_data(deps, data: bytes):
    return c.finalize_version(deps, RELEASE_A, PKG, VER, _finalize_body(sha256=hashlib.sha256(data).hexdigest()))


def _assert_refused_bench(deps, data: bytes) -> None:
    with pytest.raises(OtaRefused) as e:
        _finalize_data(deps, data)
    assert e.value.code == "BENCH_AGENT_ARTIFACT"
    assert signed_messages(deps) == []
    row = deps.catalog.item(packageId=PKG, version=VER)
    assert row["status"] == c.CATALOG_PENDING and "header" not in row


def test_bench_marker_is_the_sdv_agent_marker():
    """Pins the literal the SDV bench agent links (SDV edge/ota-extension/src/offer/car_config.cpp). This test does
    not see the SDV repo: a marker change there needs this constant changed by hand."""
    assert c.BENCH_AGENT_MARKER == BENCH


@pytest.mark.parametrize("where", ["start", "middle", "end"])
def test_finalize_refuses_an_artifact_carrying_the_bench_marker(deps, where):
    body = b"\x7fELF" + b"\x00" * 9000
    data = {"start": BENCH + body, "middle": body[:4000] + BENCH + b"\x00" + body[4000:], "end": body + BENCH}[where]
    _register_data(deps, data)
    _assert_refused_bench(deps, data)


@pytest.mark.parametrize("split", range(1, len(BENCH)))
def test_finalize_refuses_a_bench_marker_split_across_chunks(deps, split):
    artifacts_of(deps).CHUNK = 4096
    data = b"x" * (4096 - split) + BENCH + b"\x00" + b"y" * 5000     # the chunk boundary falls inside the marker
    _register_data(deps, data)
    _assert_refused_bench(deps, data)


def test_finalize_refuses_a_bench_marker_split_over_three_chunks(deps):
    artifacts_of(deps).CHUNK = 7
    data = b"head" + BENCH + b"\x00tail"
    _register_data(deps, data)
    _assert_refused_bench(deps, data)


@pytest.mark.parametrize("data", [
    b"\x7fELF" + FLEET + b"\x00" + b"\x00" * 5000,           # the fleet agent's own marker
    b"\x7fELF" + b"\x00" * 5000 + BENCH[:-1],                 # a prefix of the marker at the end of the object
    b"\x7fELF" + b"meridian-ota-agent-flavour=\x00bench",     # prefix and word apart
])
def test_finalize_accepts_artifacts_without_the_bench_marker(deps, data):
    artifacts_of(deps).CHUNK = 4096
    _register_data(deps, data)
    rec = _finalize_data(deps, data)
    assert deps.catalog.item(packageId=PKG, version=VER)["status"] == c.CATALOG_FINAL
    assert rec["headerChannel"] == "DEV"
