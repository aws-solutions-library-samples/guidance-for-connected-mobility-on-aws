# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for deployment/scripts/_lib/model_check.py (spec 2026-12-07-retire-cms-fleet-model T1.2, D2, D6, D10).

Mutant M17 (require_active_model accepts DRAFT or RETIRED) and the check_activation rules (published pointer, same ref
as the current highest ACTIVE version). Fakes refuse every write; two Stubber cases pin the real request shapes.
"""
from __future__ import annotations

import os
import sys

import boto3
import pytest
from botocore.stub import Stubber

_HERE = os.path.dirname(os.path.abspath(__file__))
_LIB = os.path.abspath(os.path.join(_HERE, "..", "_lib"))
if _LIB not in sys.path:
    sys.path.insert(0, _LIB)

import model_check as mc  # noqa: E402

NAME = "MERIDIAN-MISTRAL"
REF = "meridian-mistral-v1"


def _row(version, status, ref=REF, name=NAME):
    return {"pk": f"MODEL#{name}#{version}", "sk": f"MODEL#{name}", "modelManifestName": name,
            "modelManifestVersion": str(version), "status": status, "decoderManifestRef": ref}


class _ReadOnly:
    def put_item(self, **_kw):
        raise AssertionError("write")

    update_item = delete_item = batch_writer = put_item


class FakeModelTable(_ReadOnly):
    """Scan honours the sk filter and splits the result into pages of ``page`` items."""

    def __init__(self, rows, page=1):
        self.rows, self.page, self.calls = rows, page, []

    def scan(self, **kw):
        self.calls.append(kw)
        sk = kw["ExpressionAttributeValues"][":sk"]
        assert kw["FilterExpression"] == "sk = :sk"
        start = kw.get("ExclusiveStartKey", {}).get("i", 0)
        chunk = self.rows[start:start + self.page]
        resp = {"Items": [r for r in chunk if r["sk"] == sk]}
        if start + self.page < len(self.rows):
            resp["LastEvaluatedKey"] = {"i": start + self.page}
        return resp


class FakeDecoderTable(_ReadOnly):
    def __init__(self, pointers):
        self.pointers = pointers

    def get_item(self, *, Key, **_kw):
        assert Key["sk"] == "CURRENT_BUILD"
        ref = Key["pk"][len("DECODER#"):-len("#1")]
        item = self.pointers.get(ref)
        return {"Item": dict(item, pk=Key["pk"], sk="CURRENT_BUILD")} if item else {}


def _published(ref=REF, **over):
    p = {"syncId": f"{ref}@abc123", "s3Key": f"fwe-manifests/{ref}@abc123.bin"}
    p.update(over)
    return p


# ── require_active_model (M17) ─────────────────────────────────────────────

def test_returns_the_highest_active_version_numerically():
    t = FakeModelTable([_row(9, "ACTIVE"), _row(10, "ACTIVE"), _row(2, "ACTIVE")])
    assert mc.require_active_model(t, NAME)["modelManifestVersion"] == "10"


def test_an_active_row_on_a_later_page_is_found():
    other = [_row(1, "ACTIVE", name="MERIDIAN-AZIMUTH") for _ in range(3)]
    t = FakeModelTable(other + [_row(1, "ACTIVE")], page=1)
    assert mc.require_active_model(t, NAME)["modelManifestVersion"] == "1"
    assert len(t.calls) == 4 and all(c.get("ConsistentRead") is True for c in t.calls)


@pytest.mark.parametrize("status", ["DRAFT", "RETIRED"])
def test_a_model_without_an_active_row_is_refused(status):
    with pytest.raises(mc.ModelNotActive) as e:
        mc.require_active_model(FakeModelTable([_row(1, status)]), NAME)
    assert e.value.statuses == [status] and e.value.name == NAME


def test_an_unknown_model_is_refused_with_no_statuses():
    with pytest.raises(mc.ModelNotActive) as e:
        mc.require_active_model(FakeModelTable([_row(1, "ACTIVE", name="MERIDIAN-AZIMUTH")]), "CMS-FLEET-MODEL")
    assert e.value.statuses == []


def test_a_higher_draft_version_does_not_hide_the_active_one():
    t = FakeModelTable([_row(1, "ACTIVE"), _row(2, "DRAFT", ref="meridian-mistral-v2")])
    assert mc.require_active_model(t, NAME)["modelManifestVersion"] == "1"


# ── check_activation (D6 same-ref rule, published pointer) ────────────────

def test_a_first_activation_with_a_published_pointer_passes():
    t, d = FakeModelTable([_row(1, "DRAFT")]), FakeDecoderTable({REF: _published()})
    assert mc.check_activation(t, d, NAME, "1")["status"] == "DRAFT"


def test_a_second_version_with_the_same_ref_passes():
    t = FakeModelTable([_row(1, "ACTIVE"), _row(2, "DRAFT")])
    assert mc.check_activation(t, FakeDecoderTable({REF: _published()}), NAME, 2)["modelManifestVersion"] == "2"


def test_a_second_version_with_another_ref_is_refused():
    other = "meridian-mistral-v2"
    t = FakeModelTable([_row(1, "ACTIVE"), _row(2, "DRAFT", ref=other)])
    d = FakeDecoderTable({REF: _published(), other: _published(other)})
    with pytest.raises(mc.ActivationRefused) as e:
        mc.check_activation(t, d, NAME, "2")
    assert e.value.reason == mc.REASON_REF_CHANGE


@pytest.mark.parametrize("pointer", [
    None,                                        # no CURRENT_BUILD
    _published(s3Key=""),                        # pointer without s3Key (a SKIP for the resolver, D3)
    {"syncId": f"{REF}@abc"},                    # s3Key absent
    _published(syncId="cms-fleet-v3@abc"),       # another base's build
    _published(syncId=REF),                      # not a sync ID
    _published(syncId=f"{REF}0@abc"),            # a ref that only starts with this one (meridian-mistral-v10)
])
def test_a_ref_without_a_usable_pointer_is_refused(pointer):
    d = FakeDecoderTable({REF: pointer} if pointer else {})
    with pytest.raises(mc.ActivationRefused) as e:
        mc.check_activation(FakeModelTable([_row(1, "DRAFT")]), d, NAME, "1")
    assert e.value.reason == mc.REASON_NOT_PUBLISHED


def test_a_missing_row_or_blank_ref_is_refused():
    d = FakeDecoderTable({REF: _published()})
    with pytest.raises(mc.ActivationRefused) as e:
        mc.check_activation(FakeModelTable([_row(1, "DRAFT")]), d, NAME, "3")
    assert e.value.reason == mc.REASON_NO_ROW
    with pytest.raises(mc.ActivationRefused) as e:
        mc.check_activation(FakeModelTable([_row(1, "DRAFT", ref="  ")]), d, NAME, "1")
    assert e.value.reason == mc.REASON_NO_REF


def test_a_retired_row_is_never_activated():
    d = FakeDecoderTable({REF: _published()})
    with pytest.raises(mc.ActivationRefused) as e:
        mc.check_activation(FakeModelTable([_row(1, "RETIRED")]), d, NAME, "1")
    assert e.value.reason == mc.REASON_RETIRED
    # control: the same row as DRAFT passes
    assert mc.check_activation(FakeModelTable([_row(1, "DRAFT")]), d, NAME, "1")["status"] == "DRAFT"


# ── the real request shapes (keyword-only Table calls) ─────────────────────

@pytest.fixture
def ddb(monkeypatch):
    for k in ("AWS_PROFILE", "AWS_SESSION_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    return boto3.resource("dynamodb", region_name="us-west-2")


def test_stubbed_scan_pages_and_filter(ddb):
    t = ddb.Table("cms-staging-model-manifest")
    base = {"TableName": "cms-staging-model-manifest", "FilterExpression": "sk = :sk",
            "ExpressionAttributeValues": {":sk": f"MODEL#{NAME}"}, "ConsistentRead": True}
    with Stubber(t.meta.client) as s:
        s.add_response("scan", {"Items": [], "LastEvaluatedKey": {"pk": {"S": "x"}, "sk": {"S": "y"}}}, base)
        s.add_response("scan", {"Items": [{"pk": {"S": f"MODEL#{NAME}#1"}, "sk": {"S": f"MODEL#{NAME}"},
                                           "modelManifestVersion": {"S": "1"}, "status": {"S": "ACTIVE"}}]},
                       dict(base, ExclusiveStartKey={"pk": "x", "sk": "y"}))
        assert mc.require_active_model(t, NAME)["status"] == "ACTIVE"
        s.assert_no_pending_responses()


def test_stubbed_pointer_get_item(ddb):
    t = ddb.Table("cms-staging-decoder-manifest")
    with Stubber(t.meta.client) as s:
        s.add_response("get_item", {"Item": {"pk": {"S": f"DECODER#{REF}#1"}, "sk": {"S": "CURRENT_BUILD"},
                                             "syncId": {"S": f"{REF}@abc"}, "s3Key": {"S": "k"}}},
                       {"TableName": "cms-staging-decoder-manifest",
                        "Key": {"pk": f"DECODER#{REF}#1", "sk": "CURRENT_BUILD"}, "ConsistentRead": True})
        assert mc.published_pointer(t, REF)["syncId"] == f"{REF}@abc"
        s.assert_no_pending_responses()


# ── active_models_naming (D6, T7.8) ────────────────────────────────────────

class FakeAllModelsTable(_ReadOnly):
    """Scan returns every row unfiltered (so the function's own re-check is what decides), in pages of ``page``."""

    def __init__(self, rows, page=1):
        self.rows, self.page, self.calls = rows, page, []

    def scan(self, **kw):
        self.calls.append(kw)
        start = kw.get("ExclusiveStartKey", {}).get("i", 0)
        resp = {"Items": self.rows[start:start + self.page]}
        if start + self.page < len(self.rows):
            resp["LastEvaluatedKey"] = {"i": start + self.page}
        return resp


def test_active_models_naming_returns_every_active_row_naming_the_ref_over_pages():
    rows = [_row(1, "ACTIVE"), _row(2, "DRAFT"), _row(3, "RETIRED"), _row(4, "ACTIVE"),
            _row(1, "ACTIVE", ref="other-v1", name="OTHER"), _row(7, "ACTIVE", name="SECOND")]
    t = FakeAllModelsTable(rows, page=2)
    got = mc.active_models_naming(t, REF)
    assert [(r["modelManifestName"], r["modelManifestVersion"]) for r in got] == [
        (NAME, "1"), (NAME, "4"), ("SECOND", "7")]
    assert len(t.calls) == 3
    assert all(c["ConsistentRead"] is True for c in t.calls)
    assert t.calls[1]["ExclusiveStartKey"] == {"i": 2}


def test_active_models_naming_includes_a_lower_active_version():
    # The model's highest ACTIVE version names another ref; a lower ACTIVE version still names REF.
    t = FakeAllModelsTable([_row(1, "ACTIVE"), _row(2, "ACTIVE", ref="meridian-mistral-v2")])
    got = mc.active_models_naming(t, REF)
    assert [r["modelManifestVersion"] for r in got] == ["1"]


def test_active_models_naming_ignores_draft_and_retired_rows():
    t = FakeAllModelsTable([_row(1, "DRAFT"), _row(2, "RETIRED")])
    assert mc.active_models_naming(t, REF) == []


def test_active_models_naming_request_shape(ddb):
    table = ddb.Table("cms-staging-model-manifest")
    with Stubber(table.meta.client) as stub:
        stub.add_response("scan", {"Items": []}, {
            "TableName": "cms-staging-model-manifest",
            "FilterExpression": "#st = :active AND decoderManifestRef = :ref",
            "ExpressionAttributeNames": {"#st": "status"},
            "ExpressionAttributeValues": {":active": "ACTIVE", ":ref": REF},
            "ConsistentRead": True,
        })
        assert mc.active_models_naming(table, REF) == []
        stub.assert_no_pending_responses()
