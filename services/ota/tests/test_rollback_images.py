# SPDX-License-Identifier: Apache-2.0
"""Rollback images in the signed manifest (review W4 option A; SDV decisions.md 2026-12-12 13:55Z).

A target whose toVersion catalog row is ``bankLayout`` ``single`` ships its fromVersion FINAL row as a rollback
image: ``rollbackArtifacts[]`` in the manifest, one channel-bound header each (``rollbackHeaders``), written under
``R/rollback/`` and covered by the tested-rc check at PROD promotion.
"""
from __future__ import annotations

import copy
import hashlib
import json

import pytest

from services.ota import approvals as a
from services.ota import catalog as c
from services.ota import release_objects as ro
from services.ota import signing
from services.ota import transitions as t
from services.ota.approvals import OtaRefused
from services.ota.tests.fakes import signed_messages
from services.ota.tests.fakes import (
    RELEASE_A,
    RELEASE_B,
    TARGETS,
    artifacts_of,
    bundle_row,
    catalog_row,
    decode_signed,
    objects_of,
    sil_pass,
)

BID, VER = "meridian-m1", "5.0.0-rc"
BMS, ZCU = TARGETS
OLD_BMS = {"targetId": "BMS", "toVersion": "2.0.0", "artifactKey": "ota/artifacts/meridian-m1/BMS/2.0.0.bin",
           "sha256": "31" * 32, "headerDigest": "41" * 32}


def _single_bank(deps, **old_over) -> None:
    """BMS 2.1.0 is single-bank; its fromVersion 2.0.0 is a FINAL single-bank row (rollbackCounter 2)."""
    deps.catalog.seed(catalog_row(BMS, bankLayout="single"))
    deps.catalog.seed(catalog_row(OLD_BMS, **{"bankLayout": "single", "rollbackCounter": 2, **old_over}))


def _row(**over) -> dict:
    row = {"bundleId": BID, "model": "meridian-m1", "targets": copy.deepcopy(TARGETS),
           "installOrder": [x["targetId"] for x in TARGETS], "rollbackPolicy": "bundle"}
    row.update(over)
    return row


def _sign(deps, channel="QA", **kw) -> dict:
    return t._sign_release(deps, _row(), channel, bundle_version=VER, **kw)


def _refused(fn, code: str):
    with pytest.raises(OtaRefused) as e:
        fn()
    assert e.value.code == code, e.value
    return e


# ── MUST 1: register requires bankLayout ─────────────────────────────────────

def _body(**over) -> dict:
    body = {"model": "meridian-m1", "bankLayout": "single", "sha256": hashlib.sha256(b"img").hexdigest(),
            "headerDigest": "41" * 32, "blockId": 1, "rollbackCounter": 4, "hardwareIds": ["HW-BMS-A"],
            "addressRanges": [{"addr": 0x08020000, "len": 0x40000}]}
    body.update(over)
    return body


@pytest.mark.parametrize("layout", [None, "Single", "DUAL", "triple", "", True, 1, ["single"]])
def test_register_refuses_missing_or_other_bank_layout(deps, layout):
    body = _body(bankLayout=layout) if layout is not None else {k: v for k, v in _body().items() if k != "bankLayout"}
    before = len(deps.catalog.writes)
    _refused(lambda: c.register_version(deps, RELEASE_A, "BMS", "2.2.0", body), "INVALID_BODY")
    assert len(deps.catalog.writes) == before


@pytest.mark.parametrize("layout", ["single", "dual"])
def test_register_stores_bank_layout_and_finalize_keeps_it(deps, layout):
    out = c.register_version(deps, RELEASE_A, "BMS", "2.2.0", _body(bankLayout=layout))
    assert deps.catalog.item(packageId="BMS", version="2.2.0")["bankLayout"] == layout
    artifacts_of(deps).put(out["artifactKey"], b"img")
    fin = {k: v for k, v in _body().items() if k not in ("model", "bankLayout")}
    c.finalize_version(deps, RELEASE_A, "BMS", "2.2.0", fin)
    row = deps.catalog.item(packageId="BMS", version="2.2.0")
    assert (row["status"], row["bankLayout"]) == ("FINAL", layout)


# ── MUST 2: single-bank lookup and its refusals, all before any sign ─────────

def test_single_bank_target_without_from_version_row_refused(deps):
    deps.catalog.seed(catalog_row(BMS, bankLayout="single"))
    _refused(lambda: _sign(deps), "NO_ROLLBACK_IMAGE")
    assert signed_messages(deps) == []


def test_single_bank_from_version_row_not_final_refused(deps):
    _single_bank(deps, status="PENDING")
    _refused(lambda: _sign(deps), "NO_ROLLBACK_IMAGE")
    assert signed_messages(deps) == []


@pytest.mark.parametrize("over", [
    {"model": "meridian-m2"},
    {"artifactKey": "ota/artifacts/meridian-m2/BMS/2.0.0.bin"},
    {"artifactKey": "elsewhere/meridian-m1/BMS/2.0.0.bin"},
    {"bankLayout": "dual"},
    {"bankLayout": None},
    {"blockId": 77},                                   # review rb-cms S1: another logical block
])
def test_rollback_image_mismatch_refused(deps, over):
    _single_bank(deps, **over)
    _refused(lambda: _sign(deps), "ROLLBACK_IMAGE_MISMATCH")
    assert signed_messages(deps) == []


@pytest.mark.parametrize("layout", [None, "SINGLE", "", 2])
def test_to_version_row_without_valid_bank_layout_refused(deps, layout):
    row = catalog_row(BMS, bankLayout=layout)
    if layout is None:
        row.pop("bankLayout")
    deps.catalog.seed(row)
    _refused(lambda: _sign(deps), "INVALID_CATALOG_ROW")
    assert signed_messages(deps) == []


def test_rollback_lookup_is_consistent_read(deps):
    _single_bank(deps)
    calls = []
    real = deps.catalog.get_item

    def spy(**kw):
        calls.append(kw)
        return real(**kw)

    deps.catalog.get_item = spy
    _sign(deps)
    old = [k for k in calls if k["Key"] == {"packageId": "BMS", "version": "2.0.0"}]
    assert old and all(k.get("ConsistentRead") is True for k in old)


# ── MUST 3: manifest rollbackArtifacts ───────────────────────────────────────

def test_dual_bank_only_manifest_has_empty_rollback_artifacts(deps):
    release = _sign(deps)
    manifest = json.loads(release["manifestBytes"])
    assert manifest["rollbackArtifacts"] == [] and release["rollbackHeaders"] == []


def test_single_bank_manifest_lists_the_from_version_image(deps):
    _single_bank(deps)
    release = _sign(deps)
    body = release["manifestBytes"]
    manifest = json.loads(body)
    assert body == json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
    old = deps.catalog.item(packageId="BMS", version="2.0.0")
    header = release["rollbackHeaders"][0]["headerBytes"]
    assert manifest["rollbackArtifacts"] == [dict(t._artifact_entry("BMS", old, header), version="2.0.0")]
    assert [x["targetId"] for x in manifest["artifacts"]] == ["BMS", "ZCU_FRONT"]


def test_rollback_artifacts_follow_bundle_target_order(deps):
    zcu_old = {"targetId": "ZCU_FRONT", "toVersion": "1.3.0", "artifactKey": "ota/artifacts/meridian-m1/ZCU/1.3.bin",
               "sha256": "32" * 32, "headerDigest": "42" * 32}
    _single_bank(deps)
    deps.catalog.seed(catalog_row(ZCU, bankLayout="single"))
    deps.catalog.seed(catalog_row(zcu_old, bankLayout="single"))
    row = _row(targets=[copy.deepcopy(ZCU), copy.deepcopy(BMS)])
    release = t._sign_release(deps, row, "QA", bundle_version=VER)
    assert [x["targetId"] for x in json.loads(release["manifestBytes"])["rollbackArtifacts"]] == ["ZCU_FRONT", "BMS"]
    assert [h["targetId"] for h in release["rollbackHeaders"]] == ["ZCU_FRONT", "BMS"]


def test_artifact_key_in_both_lists_refused(deps):
    _single_bank(deps, artifactKey=ZCU["artifactKey"])
    _refused(lambda: _sign(deps), "INVALID_TARGET")
    assert signed_messages(deps) == []


# ── MUST 4: rollback headers, sign order, signLog ────────────────────────────

def test_rollback_header_encoding_and_sign_order(deps):
    _single_bank(deps)
    ledger = []
    release = _sign(deps, ledger=ledger)
    msgs = deps.signer.messages
    kinds = [decode_signed(m)["kind"] for m in msgs]
    assert kinds == ["header", "header", "header", "manifest"], "rollback header after install, before manifest"
    rb = release["rollbackHeaders"][0]
    assert msgs[2] == rb["headerBytes"] and msgs[3] == release["manifestBytes"]
    h = rb["headerBytes"]
    assert decode_signed(h)["channel"] == "QA"
    assert int.from_bytes(h[8:12], "big") == 2_000_000           # softwareVersion = fromVersion 2.0.0
    assert int.from_bytes(h[12:16], "big") == 2                   # the old row's own rollbackCounter
    assert h[-32:] == bytes.fromhex("41" * 32)
    assert rb == {"targetId": "BMS", "headerBytes": h, "signatureDer": rb["signatureDer"],
                  "headerSha256": hashlib.sha256(h).hexdigest()}
    listed = json.loads(release["manifestBytes"])["rollbackArtifacts"][0]["headerSha256"]
    assert listed == rb["headerSha256"]
    assert [e["ref"] for e in ledger] == ["QA#BMS", "QA#ZCU_FRONT", "QA#rollback#BMS", "QA#manifest"]


def test_sign_log_room_counts_rollback_headers(deps):
    _single_bank(deps)
    full = [{"kind": "channelPublish"}] * (signing.SIGN_LOG_MAX - 3)
    _refused(lambda: t._sign_release(deps, _row(signLog=full), "QA", bundle_version=VER), "SIGN_LOG_FULL")
    assert signed_messages(deps) == []
    deps.catalog.seed(catalog_row(BMS))                            # dual: 3 signatures fit
    t._sign_release(deps, _row(signLog=full), "QA", bundle_version=VER)


# ── MUST 5: before_sign roles, tested-rc check ───────────────────────────────

def test_before_sign_entries_carry_roles(deps):
    _single_bank(deps)
    seen = []
    _sign(deps, before_sign=seen.extend)
    assert [(e["targetId"], e["role"]) for e in seen] == [("BMS", "install"), ("ZCU_FRONT", "install"),
                                                         ("BMS", "rollback")]
    assert seen[2]["artifactKey"] == OLD_BMS["artifactKey"] and seen[2]["sha256"] == OLD_BMS["sha256"]


def _qa_published(deps) -> None:
    _single_bank(deps)
    deps.bundles.seed(bundle_row("DRAFT"))
    t.publish_rc(deps, RELEASE_A, BID, VER, "QA")
    row = deps.bundles.item(bundleId=BID, version=VER)
    row["silResults"] = sil_pass(row["rcManifestSha256"])
    deps.bundles.seed(row)
    t.request_promotion(deps, RELEASE_A, BID, VER)


def test_promotion_with_tested_rollback_image_passes(deps):
    _qa_published(deps)
    t.approve_promotion(deps, RELEASE_B, BID, VER)
    row = deps.bundles.item(bundleId=BID, version=VER)
    assert row["status"] == "PROD" and len(row["signedReleases"]["PROD"]["rollbackHeaders"]) == 1


def test_promotion_refused_when_rollback_row_changed_after_rc(deps):
    _qa_published(deps)
    _single_bank(deps, sha256="33" * 32)
    n = len(deps.signer.messages)
    _refused(lambda: t.approve_promotion(deps, RELEASE_B, BID, VER), "TARGETS_DIFFER")
    assert len(deps.signer.messages) == n


def test_tested_rc_entries_parse_rollback_role(deps):
    _qa_published(deps)
    entries = t._tested_rc_entries(deps.bundles.item(bundleId=BID, version=VER))
    assert [(e["targetId"], e["role"]) for e in entries] == [("BMS", "install"), ("ZCU_FRONT", "install"),
                                                            ("BMS", "rollback")]


@pytest.mark.parametrize("mangle", [
    lambda r: r.pop("rollbackHeaders"),
    lambda r: r.update(rollbackHeaders=[]),
    lambda r: r.update(rollbackHeaders=r["rollbackHeaders"] * 2),
    lambda r: r["rollbackHeaders"][0].update(headerBytes=b"MSWH-other"),
    lambda r: r.update(rollbackHeaders="x"),
])
def test_tested_rc_entries_refuse_malformed_rollback(deps, mangle):
    _qa_published(deps)
    row = deps.bundles.item(bundleId=BID, version=VER)
    mangle(row["signedReleases"]["QA"])
    _refused(lambda: t._tested_rc_entries(row), "RC_MANIFEST_MISMATCH")


def test_swapping_install_and_rollback_roles_refused(deps):
    digest = "ab" * 32
    install = {"targetId": "BMS", "artifactKey": "k/new", "sha256": "11" * 32, "headerDigest": "21" * 32,
               "role": "install"}
    rollback = {"targetId": "BMS", "artifactKey": "k/old", "sha256": "31" * 32, "headerDigest": "41" * 32,
                "role": "rollback"}
    bundle = {"rcManifestSha256": digest, "silResults": sil_pass(digest), "targets": [install, rollback]}
    a.check_sil_gate(bundle, [dict(install), dict(rollback)], deps.gate_config)
    swapped = [dict(install, role="rollback"), dict(rollback, role="install")]
    _refused(lambda: a.check_sil_gate(bundle, swapped, deps.gate_config), "TARGETS_DIFFER")


# ── MUST 6: release objects under R/rollback/ ────────────────────────────────

def test_release_objects_write_rollback_headers_after_install_before_manifest_sig(deps):
    _single_bank(deps)
    deps.bundles.seed(bundle_row("DRAFT"))
    t.publish_rc(deps, RELEASE_A, BID, VER, "QA")
    release = deps.bundles.item(bundleId=BID, version=VER)["signedReleases"]["QA"]
    prefix = release["manifestKey"].removesuffix("/manifest.json")
    rb = release["rollbackHeaders"][0]
    assert objects_of(deps).puts == [
        f"{prefix}/headers/BMS.header.bin", f"{prefix}/headers/BMS.header.sig",
        f"{prefix}/headers/ZCU_FRONT.header.bin", f"{prefix}/headers/ZCU_FRONT.header.sig",
        f"{prefix}/rollback/BMS.header.bin", f"{prefix}/rollback/BMS.header.sig",
        f"{prefix}/manifest.json.sig", f"{prefix}/manifest.json"]
    stored = objects_of(deps).objects
    assert stored[f"{prefix}/rollback/BMS.header.bin"][0] == rb["headerBytes"]
    assert stored[f"{prefix}/rollback/BMS.header.sig"][0] == rb["signatureDer"]


def _stored_qa_row(deps) -> dict:
    _single_bank(deps)
    deps.bundles.seed(bundle_row("DRAFT"))
    t.publish_rc(deps, RELEASE_A, BID, VER, "QA")
    return deps.bundles.item(bundleId=BID, version=VER)


@pytest.mark.parametrize("mangle", [
    lambda r: r.pop("rollbackHeaders"),
    lambda r: r.update(rollbackHeaders=None),
    lambda r: r.update(rollbackHeaders=["x"]),
    lambda r: r.update(rollbackHeaders=r["rollbackHeaders"] * 2),
    lambda r: r["rollbackHeaders"][0].update(headerSha256="00" * 32),
    lambda r: r["rollbackHeaders"][0].update(targetId="../BMS"),
    lambda r: r["rollbackHeaders"][0].update(signatureDer=b""),
])
def test_release_objects_refuse_malformed_rollback_headers(deps, mangle):
    row = _stored_qa_row(deps)
    mangle(row["signedReleases"]["QA"])
    _refused(lambda: ro.release_objects(row, "QA"), "INVALID_RELEASE")


# ── review rb-cms W1: a refused store after signing logs every rollback-header signature too ──


def test_publish_rc_refused_store_logs_rollback_header_signatures(deps, capsys):
    _single_bank(deps)
    deps.bundles.seed(bundle_row("DRAFT"))
    deps.bundles.force_condition_failure = True
    with pytest.raises(t.TransitionRefused):
        t.publish_rc(deps, RELEASE_A, BID, VER, "QA")
    lines = [json.loads(x) for x in capsys.readouterr().out.splitlines() if x.startswith("{")]
    lines = [x for x in lines if x.get("event") == "ota_sign_unstored"]
    signed = [hashlib.sha256(m).hexdigest() for m in deps.signer.messages]
    assert len(deps.signer.messages) == 4                      # BMS, ZCU, BMS rollback, manifest
    assert [x["sha256"] for x in lines] == signed              # one line per signature, in sign order
    assert [x["kind"] for x in lines] == ["header", "header", "header", "manifest"]
    assert [x.get("targetId") for x in lines[:3]] == ["BMS", "ZCU_FRONT", "BMS"]
    assert all(x["channel"] == "QA" and x["signedAtMs"] == deps.now_ms() for x in lines)
