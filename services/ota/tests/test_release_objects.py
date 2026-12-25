# SPDX-License-Identifier: Apache-2.0
"""T5.2e: a signed release is published to S3 (write-once, from the stored release) and campaigns copy its location."""
from __future__ import annotations

import io

import pytest
from botocore.exceptions import ClientError

from services.ota import release_objects as ro
from services.ota import transitions as t
from services.ota.approvals import OtaRefused
from services.ota.tests.fakes import signed_messages
from services.ota.tests.fakes import (ARTIFACT_HOST, MANIFEST_PROD, OPERATOR_A, OPERATOR_B, PROD_MANIFEST_KEY,
                                      RELEASE_A, RELEASE_B, TARGETS, bundle_row, campaign_body, campaign_row,
                                      catalog_row, objects_of, prod_released_bundle_row)

BID, VER = "meridian-m1", "5.0.0-rc"


def _prefix(channel: str, version: str = VER) -> str:
    return f"ota/artifacts/meridian-m1/bundles/{BID}/{version}/{channel}"


def _expected(release: dict, prefix: str) -> dict:
    out = {}
    for h in release["headers"]:
        out[f"{prefix}/headers/{h['targetId']}.header.bin"] = h["headerBytes"]
        out[f"{prefix}/headers/{h['targetId']}.header.sig"] = h["signatureDer"]
    out[f"{prefix}/manifest.json.sig"] = release["manifestSignature"]
    out[f"{prefix}/manifest.json"] = release["manifestBytes"]
    return out


def _stored(deps) -> dict:
    return {k: v[0] for k, v in objects_of(deps).objects.items()}


def _promote(deps):
    deps.bundles.seed(bundle_row("QA"))
    t.request_promotion(deps, RELEASE_A, BID, VER)
    t.approve_promotion(deps, RELEASE_B, BID, VER)
    return deps.bundles.item(bundleId=BID, version=VER)


# ── publication per channel ──────────────────────────────────────────────────


@pytest.mark.parametrize("channel", ["DEV", "QA"])
def test_publish_rc_writes_keys_and_bytes_from_the_stored_release(deps, channel):
    deps.bundles.seed(bundle_row("DRAFT"))
    t.publish_rc(deps, RELEASE_A, BID, VER, channel)
    release = deps.bundles.item(bundleId=BID, version=VER)["signedReleases"][channel]
    assert release["manifestKey"] == f"{_prefix(channel)}/manifest.json"
    assert _stored(deps) == _expected(release, _prefix(channel))
    puts = objects_of(deps).puts
    assert puts[-1] == release["manifestKey"] and puts[-2] == release["manifestKey"] + ".sig"
    assert objects_of(deps).objects[release["manifestKey"]][1] == "application/json"


def test_header_keys_are_per_release_not_the_shared_artifact_key(deps):
    deps.bundles.seed(bundle_row("DRAFT"))
    t.publish_rc(deps, RELEASE_A, BID, VER, "DEV")
    for target in TARGETS:
        assert f"{target['artifactKey']}.header.bin" not in objects_of(deps).objects
        assert f"{_prefix('DEV')}/headers/{target['targetId']}.header.bin" in objects_of(deps).objects


def test_dev_then_qa_both_publish(deps):
    deps.bundles.seed(bundle_row("DRAFT"))
    t.publish_rc(deps, RELEASE_A, BID, VER, "DEV")
    t.publish_rc(deps, RELEASE_A, BID, VER, "QA")
    releases = deps.bundles.item(bundleId=BID, version=VER)["signedReleases"]
    assert _stored(deps) == {**_expected(releases["DEV"], _prefix("DEV")), **_expected(releases["QA"], _prefix("QA"))}


def test_approve_promotion_publishes_prod_without_rc(deps):
    row = _promote(deps)
    release = row["signedReleases"]["PROD"]
    assert release["manifestKey"] == f"{_prefix('PROD', '5.0.0')}/manifest.json"
    assert _stored(deps) == _expected(release, _prefix("PROD", "5.0.0"))


def test_objects_are_written_after_the_row(deps):
    deps.bundles.seed(bundle_row("DRAFT"))
    seen = []
    put = deps.put_object_once
    deps.put_object_once = lambda k, b, c: (seen.append(deps.bundles.item(bundleId=BID, version=VER)["status"]),
                                            put(k, b, c))
    t.publish_rc(deps, RELEASE_A, BID, VER, "DEV")
    assert seen and set(seen) == {"DEV"}, "an object was written before the DEV row write"


def test_publication_never_resigns(deps):
    deps.bundles.seed(bundle_row("DRAFT"))
    t.publish_rc(deps, RELEASE_A, BID, VER, "DEV")
    row = deps.bundles.item(bundleId=BID, version=VER)
    signed = len(deps.signer.messages)
    ro.publish_release_objects(deps, row, "DEV")
    assert len(deps.signer.messages) == signed
    assert _stored(deps) == _expected(row["signedReleases"]["DEV"], _prefix("DEV"))


def test_retry_after_mid_publish_failure_writes_the_rest(deps):
    deps.bundles.seed(bundle_row("DRAFT"))
    objects_of(deps).fail_after = 2
    with pytest.raises(RuntimeError):
        t.publish_rc(deps, RELEASE_A, BID, VER, "DEV")
    row = deps.bundles.item(bundleId=BID, version=VER)
    assert row["status"] == "DEV"                       # the row is the source of truth
    assert len(objects_of(deps).objects) == 2
    assert row["signedReleases"]["DEV"]["manifestKey"] not in objects_of(deps).objects
    ro.publish_release_objects(deps, row, "DEV")          # the repair
    assert _stored(deps) == _expected(row["signedReleases"]["DEV"], _prefix("DEV"))


def test_existing_object_with_different_bytes_is_refused(deps):
    row = prod_released_bundle_row()
    key = f"{_prefix('PROD', '4.0.0')}/headers/BMS.header.bin"
    objects_of(deps).objects[key] = (b"other bytes", "application/octet-stream")
    with pytest.raises(OtaRefused) as e:
        ro.publish_release_objects(deps, row, "PROD")
    assert e.value.code == "RELEASE_OBJECT_CONFLICT"
    assert PROD_MANIFEST_KEY not in objects_of(deps).objects


def test_no_object_store_refuses_before_any_write_or_sign(deps):
    deps.put_object_once = None
    deps.bundles.seed(bundle_row("DRAFT"))
    with pytest.raises(OtaRefused) as e:
        t.publish_rc(deps, RELEASE_A, BID, VER, "DEV")
    assert e.value.code == "NO_OBJECT_STORE"
    assert deps.bundles.writes == [] and signed_messages(deps) == []
    with pytest.raises(OtaRefused) as e:
        ro.publish_release_objects(deps, prod_released_bundle_row(), "PROD")
    assert e.value.code == "NO_OBJECT_STORE"


def test_release_with_foreign_manifest_key_is_refused_with_nothing_written(deps):
    row = prod_released_bundle_row()
    row["signedReleases"]["PROD"]["manifestKey"] = "ota/artifacts/other/bundles/x/5.0.0/PROD/manifest.json"
    with pytest.raises(OtaRefused) as e:
        ro.publish_release_objects(deps, row, "PROD")
    assert e.value.code == "RELEASE_MISMATCH"
    assert objects_of(deps).objects == {}


# ── production write-once over S3 (412 → GET compare) ────────────────────────


class _S3:
    def __init__(self, existing: bytes | None):
        self.existing, self.puts = existing, []

    def put_object(self, **kw):
        self.puts.append(kw)
        if self.existing is not None:
            raise ClientError({"Error": {"Code": "PreconditionFailed", "Message": "At least one precondition"},
                               "ResponseMetadata": {"HTTPStatusCode": 412}}, "PutObject")

    def get_object(self, **kw):
        return {"Body": io.BytesIO(self.existing)}


def test_s3_put_is_conditional_on_absence():
    s3 = _S3(None)
    ro.s3_put_object_once(s3, "bucket")("k", b"body", "application/json")
    assert s3.puts == [{"Bucket": "bucket", "Key": "k", "Body": b"body", "ContentType": "application/json",
                        "IfNoneMatch": "*"}]


def test_s3_412_with_equal_bytes_is_success():
    ro.s3_put_object_once(_S3(b"body"), "bucket")("k", b"body", "application/json")


def test_s3_412_with_different_bytes_is_refused():
    with pytest.raises(OtaRefused) as e:
        ro.s3_put_object_once(_S3(b"other"), "bucket")("k", b"body", "application/json")
    assert e.value.code == "RELEASE_OBJECT_CONFLICT"


# ── model binding at sign time ───────────────────────────────────────────────


def test_bundle_without_model_is_refused_with_nothing_signed(deps):
    row = bundle_row("DRAFT")
    del row["model"]
    deps.bundles.seed(row)
    with pytest.raises(OtaRefused) as e:
        t.publish_rc(deps, RELEASE_A, BID, VER, "DEV")
    assert e.value.code == "NO_MODEL"
    assert signed_messages(deps) == [] and deps.bundles.writes == [] and objects_of(deps).objects == {}


def test_create_bundle_draft_requires_model(deps):
    body = {"bundleId": BID, "version": VER, "targets": bundle_row("DRAFT")["targets"],
            "installOrder": ["BMS", "ZCU_FRONT"], "rollbackPolicy": "bundle"}
    with pytest.raises(OtaRefused) as e:
        t.create_bundle_draft(deps, RELEASE_A, body)
    assert e.value.code == "INVALID_BODY"
    assert deps.bundles.writes == []


@pytest.mark.parametrize("over", [{"model": "meridian-x9"},
                                  {"artifactKey": "ota/artifacts/meridian-x9/BMS/2.1.0.bin"}],
                         ids=["catalog-model", "artifact-key-prefix"])
def test_catalog_row_for_another_model_is_refused_with_nothing_signed(deps, over):
    deps.catalog.seed(catalog_row(TARGETS[0], **over))
    row = bundle_row("DRAFT")
    for target in row["targets"]:
        target.pop("artifactKey")          # let the catalog row alone decide the key
    deps.bundles.seed(row)
    with pytest.raises(OtaRefused) as e:
        t.publish_rc(deps, RELEASE_A, BID, VER, "DEV")
    assert e.value.code == "MODEL_MISMATCH"
    assert signed_messages(deps) == [] and deps.bundles.writes == []


# ── campaigns copy the release ───────────────────────────────────────────────


def test_create_campaign_copies_the_release_location(deps):
    row = t.create_campaign(deps, OPERATOR_A, campaign_body(ratePerSecond=50))
    stored = deps.campaigns.item(campaignId="camp-1")
    assert stored["manifestKey"] == PROD_MANIFEST_KEY == row["manifestKey"]
    assert stored["manifestUrlHost"] == ARTIFACT_HOST
    assert stored["fromVersions"] == {"BMS": "2.0.0", "ZCU_FRONT": "1.3.0"}
    assert stored["ratePerSecond"] == 50


def test_campaign_host_is_the_releases_not_the_current_config(deps):
    deps.artifact_host = "elsewhere.s3.us-east-1.amazonaws.com"
    t.create_campaign(deps, OPERATOR_A, campaign_body())
    assert deps.campaigns.item(campaignId="camp-1")["manifestUrlHost"] == ARTIFACT_HOST


def test_create_campaign_dev_reads_the_rc_row(deps):
    deps.bundles.seed(bundle_row("DRAFT"))
    release = t.publish_rc(deps, RELEASE_A, BID, VER, "DEV")
    t.create_campaign(deps, OPERATOR_A, campaign_body(channel="DEV", bundleVersion=VER,
                                                      manifestSha256=release["manifestSha256"]))
    assert deps.campaigns.item(campaignId="camp-1")["manifestKey"] == f"{_prefix('DEV')}/manifest.json"


def test_rate_absent_is_not_stored(deps):
    t.create_campaign(deps, OPERATOR_A, campaign_body())
    assert "ratePerSecond" not in deps.campaigns.item(campaignId="camp-1")


@pytest.mark.parametrize("body,code", [
    (campaign_body(manifestSha256="cc" * 32), "RELEASE_MISMATCH"),
    # cohort.model follows the campaign model so the refusal is the bundle-model check, not COHORT_MODEL_MISMATCH.
    (campaign_body(model="meridian-x9", cohort=dict(campaign_body()["cohort"], model="meridian-x9")),
     "RELEASE_MISMATCH"),
    (campaign_body(bundleVersion="9.9.9"), "RELEASE_NOT_FOUND"),
    (campaign_body(channel="QA"), "RELEASE_NOT_FOUND"),
    (campaign_body(ratePerSecond=0), "INVALID_BODY"),
    (campaign_body(ratePerSecond=1001), "INVALID_BODY"),
    (campaign_body(ratePerSecond="5"), "INVALID_BODY"),
    (campaign_body(ratePerSecond=True), "INVALID_BODY"),
], ids=["digest", "model", "no-row", "no-channel-release", "rate-0", "rate-1001", "rate-str", "rate-bool"])
def test_create_campaign_refusals_write_nothing(deps, body, code):
    with pytest.raises(OtaRefused) as e:
        t.create_campaign(deps, OPERATOR_A, body)
    assert e.value.code == code
    assert deps.campaigns.writes == []


@pytest.mark.parametrize("field", ["manifestKey", "manifestUrlHost", "fromVersions", "ratePerSecond"])
def test_update_campaign_refuses_release_fields(deps, field):
    deps.campaigns.seed(campaign_row("CREATED"))
    with pytest.raises(OtaRefused) as e:
        t.update_campaign(deps, OPERATOR_A, "camp-1", {field: "x"})
    assert e.value.code == "INVALID_BODY"
    assert deps.campaigns.writes == []


# ── approve_start repairs the publication ────────────────────────────────────


def _start_requested(deps):
    deps.campaigns.seed(campaign_row("CREATED"))
    deps.assignments.append("camp-1", 1, ["MER00000000000101", "MER00000000000102"])
    t.request_start(deps, OPERATOR_A, "camp-1")


def test_approve_start_publishes_the_campaign_release(deps):
    _start_requested(deps)
    t.approve_start(deps, OPERATOR_B, "camp-1")
    release = prod_released_bundle_row()["signedReleases"]["PROD"]
    assert _stored(deps) == _expected(release, _prefix("PROD", "4.0.0"))
    assert deps.campaigns.item(campaignId="camp-1")["status"] == t.CAMPAIGN_RUNNING


def test_approve_start_publication_failure_leaves_the_row_unchanged(deps):
    _start_requested(deps)
    before = deps.campaigns.item(campaignId="camp-1")
    objects_of(deps).fail_after = 1
    with pytest.raises(RuntimeError):
        t.approve_start(deps, OPERATOR_B, "camp-1")
    assert deps.campaigns.item(campaignId="camp-1") == before
    assert signed_messages(deps) == []


def test_approve_start_refuses_when_the_bundle_release_changed(deps):
    _start_requested(deps)
    deps.bundles.seed(prod_released_bundle_row(signedReleases={}))
    before = deps.campaigns.item(campaignId="camp-1")
    with pytest.raises(OtaRefused) as e:
        t.approve_start(deps, OPERATOR_B, "camp-1")
    assert e.value.code == "RELEASE_NOT_FOUND"
    assert deps.campaigns.item(campaignId="camp-1") == before and objects_of(deps).objects == {}


def test_manifest_prod_digest_fixture_is_the_campaign_body_digest():
    assert campaign_body()["manifestSha256"] == MANIFEST_PROD
