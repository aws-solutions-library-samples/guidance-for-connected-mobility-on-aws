# SPDX-License-Identifier: Apache-2.0
"""D30: the signed wave authorization is a serialized meridian.ota.v1.WaveAuthorization.

The expected values are pinned here as constants so these tests always run. When the SDV repo is a
sibling checkout (or ``SDV_REPO_PATH`` is set), the extra tests check that the pins still match it.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path

import pytest

from services.ota import ota_pb2
from services.ota import signing as s

# SHA-256 of the SDV ota.proto that services/ota/ota_pb2.py was generated from. Update together with
# a regenerated ota_pb2.py, never alone.
PROTO_SHA256 = "cb07244a1b73cc072d8f630ccae0a748257ab0ccdaa6499ff5daaa327830a69d"

# Golden vector, copied from SDV edge/ota-extension/test/fixtures/wave_authorization_golden.json.
GOLDEN_FIELDS = {
    "approval_id": "appr-0001",
    "campaign_id": "camp-0001",
    "channel": 3,
    "issued_at_ms": 1796860800001,
    "manifest_sha256": "a1" * 32,
    "model": "meridian-sedan",
    "not_after_ms": 1797465600000,
    "not_before_ms": 1796860800000,
    "vin_merkle_root": "8318e7b4485067d4ef65f27d5f6cf999bb459ed293754ccf88ed42876cce98a5",
    "wave": 1,
}
GOLDEN_SHA256 = "1d0d34a264e842327ccae823bd07f0ce727a74db760c5454f9da3d3fd78571e2"
DEFAULTS_OMITTED_SHA256 = "2fe601d7369c9e493972f88a320f9301e18a2e3657fb132879fc854cad05840f"

_WORKTREE = Path(__file__).resolve().parents[3]
_SDV = Path(os.environ.get("SDV_REPO_PATH") or _WORKTREE.parent / "guidance-for-software-defined-vehicles-on-aws")
_EXT = _SDV / "edge" / "ota-extension"
_PROTO = _EXT / "proto" / "meridian" / "ota" / "v1" / "ota.proto"
_GOLDEN = _EXT / "test" / "fixtures" / "wave_authorization_golden.json"
_GENCODE = Path(__file__).resolve().parents[1] / "ota_pb2.py"

_needs_sibling = pytest.mark.skipif(not (_PROTO.is_file() and _GOLDEN.is_file()),
                                    reason=f"SDV repo not found at {_SDV}")


def _message(fields: dict) -> ota_pb2.WaveAuthorization:
    f = dict(fields)
    f["manifest_sha256"] = bytes.fromhex(f["manifest_sha256"])
    f["vin_merkle_root"] = bytes.fromhex(f["vin_merkle_root"])
    return ota_pb2.WaveAuthorization(**f)


# ── always run ──


def test_gencode_header_records_the_pinned_proto_sha256():
    header = _GENCODE.read_text().split('"""', 1)[0]
    assert f"# Source SHA-256: {PROTO_SHA256}" in header
    assert re.search(r"# Generator: protoc \(libprotoc [0-9.]+\)", header)


def test_gencode_descriptor_has_the_authorization_fields():
    names = {f.name: f.number for f in ota_pb2.WaveAuthorization.DESCRIPTOR.fields}
    assert names == {"campaign_id": 1, "wave": 2, "manifest_sha256": 3, "model": 4, "channel": 5,
                     "vin_merkle_root": 6, "not_before_ms": 7, "not_after_ms": 8, "approval_id": 9,
                     "issued_at_ms": 10}
    assert {f.name: f.number for f in ota_pb2.SignedWaveAuthorization.DESCRIPTOR.fields} == {
        "authorization_bytes": 1, "signature_der": 2}


def test_golden_serialization_matches_pinned_sha256():
    raw = s.serialize_authorization(_message(GOLDEN_FIELDS))
    assert hashlib.sha256(raw).hexdigest() == GOLDEN_SHA256


def test_defaults_are_not_written():
    fields = dict(GOLDEN_FIELDS, approval_id="", channel=0, wave=0)
    assert hashlib.sha256(s.serialize_authorization(_message(fields))).hexdigest() == DEFAULTS_OMITTED_SHA256


def test_builder_produces_the_golden_bytes():
    """build_wave_authorization from a campaign row with the golden values gives the golden bytes."""
    campaign = {"campaignId": GOLDEN_FIELDS["campaign_id"], "manifestSha256": GOLDEN_FIELDS["manifest_sha256"],
                "model": GOLDEN_FIELDS["model"], "channel": "PROD"}
    auth = s.build_wave_authorization(
        campaign=campaign, wave=GOLDEN_FIELDS["wave"], vin_merkle_root=GOLDEN_FIELDS["vin_merkle_root"],
        approval_id=GOLDEN_FIELDS["approval_id"], not_before_ms=GOLDEN_FIELDS["not_before_ms"],
        not_after_ms=GOLDEN_FIELDS["not_after_ms"], issued_at_ms=GOLDEN_FIELDS["issued_at_ms"])
    # The three int64 values are distinct, so a builder that swaps any two of them fails here.
    assert auth.issued_at_ms == GOLDEN_FIELDS["issued_at_ms"]
    assert auth.not_before_ms == GOLDEN_FIELDS["not_before_ms"]
    assert auth.not_after_ms == GOLDEN_FIELDS["not_after_ms"]
    assert hashlib.sha256(s.serialize_authorization(auth)).hexdigest() == GOLDEN_SHA256


def test_golden_int64_fields_are_distinct():
    values = [GOLDEN_FIELDS[n] for n in ("issued_at_ms", "not_before_ms", "not_after_ms")]
    assert len(set(values)) == 3


def test_builder_refuses_window_over_7_days():
    campaign = {"campaignId": "camp-0001", "manifestSha256": "a1" * 32, "model": "meridian-sedan", "channel": "PROD"}
    nb = GOLDEN_FIELDS["not_before_ms"]
    with pytest.raises(s.SigningRefused):
        s.build_wave_authorization(campaign=campaign, wave=1, vin_merkle_root=GOLDEN_FIELDS["vin_merkle_root"],
                                   approval_id="appr-0001", not_before_ms=nb,
                                   not_after_ms=nb + s.MAX_WAVE_WINDOW_MS + 1, issued_at_ms=nb)


# ── parity with the SDV repo, when present ──


@_needs_sibling
def test_sdv_proto_matches_the_gencode_source():
    assert hashlib.sha256(_PROTO.read_bytes()).hexdigest() == PROTO_SHA256, (
        "SDV ota.proto changed: regenerate services/ota/ota_pb2.py and update PROTO_SHA256")


@_needs_sibling
def test_sdv_golden_vector_matches_the_pins():
    cases = {c["case"]: c for c in json.loads(_GOLDEN.read_text())["cases"]}
    golden = cases["all_fields_set"]
    assert golden["fields"] == GOLDEN_FIELDS and golden["sha256"] == GOLDEN_SHA256
    assert s.serialize_authorization(_message(golden["fields"])) == bytes.fromhex(golden["bytes"])
    for case in cases.values():
        raw = s.serialize_authorization(_message(case["fields"]))
        assert raw.hex() == case["bytes"] and hashlib.sha256(raw).hexdigest() == case["sha256"]
    assert cases["defaults_omitted"]["sha256"] == DEFAULTS_OMITTED_SHA256
