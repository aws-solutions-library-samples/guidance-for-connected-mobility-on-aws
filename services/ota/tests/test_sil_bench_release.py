# SPDX-License-Identifier: Apache-2.0
"""A SiL bench campaign carries what the Flink sync job's offer needs, as ``transitions.create_campaign`` does:
``manifestKey``, ``manifestUrlHost`` (the QA release's ``artifactHost``) and ``fromVersions``; the QA release's
objects are (re)published before the campaign write. Refusals write nothing (no row, no sign, no object)."""
from __future__ import annotations

import pytest

from services.ota import release_objects, sil
from services.ota.approvals import OtaRefused
from services.ota.tests.fakes import signed_messages
from services.ota.tests.fakes import (
    ARTIFACT_HOST,
    QA_MANIFEST_KEY,
    RUNNER,
    TARGETS,
    bundle_row,
    objects_of,
    qa_release,
    qa_released_bundle_row,
)

BENCH_VIN = "MER00000000000101"


def _body(**over) -> dict:
    body = {"bundleId": "meridian-m1", "bundleVersion": "5.0.0-rc", "channel": "QA", "vins": [BENCH_VIN],
            "ttlSeconds": 3600}
    body.update(over)
    return body


def _assert_nothing_written(deps):
    assert deps.campaigns.items == {}
    assert signed_messages(deps) == []
    assert objects_of(deps).objects == {}


def test_bench_row_carries_the_release_fields(deps):
    deps.bundles.seed(qa_released_bundle_row())
    out = sil.create_bench_campaign(deps, RUNNER, _body())
    row = deps.campaigns.item(campaignId=out["campaignId"])
    assert row.get("manifestKey") == QA_MANIFEST_KEY
    assert row.get("manifestUrlHost") == ARTIFACT_HOST
    assert row.get("fromVersions") == {t["targetId"]: t["fromVersion"] for t in TARGETS}
    assert row.get("manifestSha256") == qa_release()["manifestSha256"]
    assert row["model"] == "meridian-m1" and row["cohort"]["model"] == "meridian-m1"


def test_bench_campaign_publishes_the_qa_release_before_the_campaign_write(deps):
    deps.bundles.seed(qa_released_bundle_row())
    seen = []
    put = deps.campaigns.put_item

    def recording_put(**kw):
        seen.append(set(objects_of(deps).objects))
        return put(**kw)

    deps.campaigns.put_item = recording_put
    sil.create_bench_campaign(deps, RUNNER, _body())
    expected = {k for k, _, _ in release_objects.release_objects(qa_released_bundle_row(), "QA")}
    assert seen == [expected]
    assert QA_MANIFEST_KEY in expected


@pytest.mark.parametrize("row,code", [
    (bundle_row("QA", signedReleases=None), "BUNDLE_NOT_QA"),
    (qa_released_bundle_row(signedReleases={"QA": qa_release(manifestKey=None)}), "BUNDLE_NOT_QA"),
    (qa_released_bundle_row(signedReleases={"QA": qa_release(manifestKey="")}), "BUNDLE_NOT_QA"),
    (qa_released_bundle_row(signedReleases={"QA": qa_release(artifactHost=None)}), "BUNDLE_NOT_QA"),
    (qa_released_bundle_row(signedReleases={"QA": qa_release(manifestSha256=None)}), "BUNDLE_NOT_QA"),
    (qa_released_bundle_row(model=None), "NO_MODEL"),
    (qa_released_bundle_row(model=""), "NO_MODEL"),
], ids=["no-qa-release", "no-manifest-key", "empty-manifest-key", "no-artifact-host", "no-digest-rc-fallback",
        "no-model", "empty-model"])
def test_bench_campaign_refuses_without_release_fields_or_model(deps, row, code):
    deps.bundles.seed(row)
    with pytest.raises(OtaRefused) as e:
        sil.create_bench_campaign(deps, RUNNER, _body())
    assert e.value.code == code
    assert isinstance(e.value, sil.SilRefused)
    _assert_nothing_written(deps)


def test_bench_campaign_refuses_with_no_object_store(deps):
    deps.bundles.seed(qa_released_bundle_row())
    deps.put_object_once = None
    with pytest.raises(OtaRefused) as e:
        sil.create_bench_campaign(deps, RUNNER, _body())
    assert e.value.code == "NO_OBJECT_STORE"
    assert deps.campaigns.items == {}
    assert signed_messages(deps) == []


# ── Stored release bytes must match their signed digests before anything is written ──


def _tampered_header() -> dict:
    rel = qa_release()
    rel["headers"][1] = dict(rel["headers"][1], headerBytes=b"MSWH-QA-tampered")
    return rel


@pytest.mark.parametrize("release", [qa_release(manifestBytes=b'{"bundleId":"other"}'), _tampered_header()],
                         ids=["manifest-bytes", "second-header-bytes"])
def test_publish_refuses_bytes_that_do_not_match_their_digest(deps, release):
    row = qa_released_bundle_row(signedReleases={"QA": release})
    with pytest.raises(release_objects.ReleaseRefused) as e:
        release_objects.publish_release_objects(deps, row, "QA")
    assert e.value.code == "INVALID_RELEASE"
    assert objects_of(deps).objects == {}


def test_bench_campaign_refuses_a_release_whose_bytes_do_not_match(deps):
    deps.bundles.seed(qa_released_bundle_row(signedReleases={"QA": _tampered_header()}))
    with pytest.raises(OtaRefused) as e:
        sil.create_bench_campaign(deps, RUNNER, _body())
    assert e.value.code == "INVALID_RELEASE"
    _assert_nothing_written(deps)
