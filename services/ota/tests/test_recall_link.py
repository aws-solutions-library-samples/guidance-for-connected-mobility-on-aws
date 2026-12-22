# SPDX-License-Identifier: Apache-2.0
"""Recall link check at campaign create (SDV OTA D-223b), unit and through the API.

Mutations this file catches (prompt 223):
  M-RL-1  skip the model check                -> test_model_mismatch_refused, test_api_create_refuses_model_mismatch
  M-RL-2  accept a stale index                -> test_stale_index_refused (26 h + 1 s)
  M-RL-3  treat an unreadable index as empty  -> test_unreadable_index_refused
"""
from __future__ import annotations

import io
import json

import pytest

import services.ota.api as api
from services.ota import recall_link, transitions
from services.ota.recall_link import RecallLinkRefused, check_recall_link, parse_index
from services.ota.tests.fakes import (NOW_MS, OPERATOR_A, RECALL_MODEL, api_event, campaign_body,
                                      recall_body, recall_index_bytes, use_recall_model)

H_MS = 3600 * 1000


def _check(index: bytes | None = None, *, rid="25V-001", model=RECALL_MODEL, now_ms=NOW_MS):
    data = recall_index_bytes() if index is None else index
    return check_recall_link(lambda: data, now_ms, rid, model)


def _code(fn, *a, **kw) -> str:
    with pytest.raises(RecallLinkRefused) as e:
        fn(*a, **kw)
    return e.value.code


# ── unit: the check ──────────────────────────────────────────────────────────

def test_issued_recall_covering_the_model_passes():
    assert _check()["recall_class"] == "safety"
    assert _check(model="MERIDIAN-WINDROSE")["campaign_id"] == "25V-001"


def test_unknown_recall_refused():
    assert _code(_check, rid="25V-999") == "RECALL_NOT_FOUND"


@pytest.mark.parametrize("model", ["MERIDIAN-M1", "meridian-azimuth", "AZIMUTH", "MERIDIAN-AZIMUTH2", "",
                                   None, "MERIDIAN-"])
def test_model_mismatch_refused(model):
    """M-RL-1: the recall exists, but its models do not name this thing type."""
    assert _code(_check, model=model) == "RECALL_MODEL_MISMATCH"


def test_recall_with_no_models_covers_nothing():
    idx = recall_index_bytes([{"campaign_id": "25V-001", "recall_class": "safety", "models": []}])
    assert _code(_check, idx) == "RECALL_MODEL_MISMATCH"


def test_model_upper_cased_from_the_recall():
    idx = recall_index_bytes([{"campaign_id": "25V-001", "recall_class": "safety", "models": ["azimuth"]}])
    assert _check(idx)["campaign_id"] == "25V-001"


@pytest.mark.parametrize("age_ms", [26 * H_MS + 1000, 30 * 24 * H_MS])
def test_stale_index_refused(age_ms):
    """M-RL-2: older than 26 h fails closed."""
    idx = recall_index_bytes(computed_at_ms=NOW_MS - age_ms)
    assert _code(_check, idx) == "RECALL_SOURCE_UNAVAILABLE"


def test_index_just_inside_26h_is_fresh():
    idx = recall_index_bytes(computed_at_ms=NOW_MS - 26 * H_MS + 1000)
    assert _check(idx)["campaign_id"] == "25V-001"


def test_future_dated_index_refused_beyond_5_min_skew():
    assert _code(_check, recall_index_bytes(computed_at_ms=NOW_MS + 5 * 60 * 1000 + 1000)) \
        == "RECALL_SOURCE_UNAVAILABLE"
    assert _check(recall_index_bytes(computed_at_ms=NOW_MS + 4 * 60 * 1000))["campaign_id"] == "25V-001"


def _doc(**over) -> bytes:
    doc = json.loads(recall_index_bytes())
    doc.update(over)
    return json.dumps(doc).encode()


@pytest.mark.parametrize("raw", [
    b"", b"not json", b"[]", b"null", "é".encode("latin-1"),
    _doc(schemaVersion=2), _doc(schemaVersion=True), _doc(schemaVersion="1"),
    _doc(computed_at=None), _doc(computed_at="2025-12-06T05:46:40"), _doc(computed_at="yesterday"),
    _doc(campaigns=None), _doc(campaigns={"25V-001": {}}),
    _doc(campaigns=[None]),
    _doc(campaigns=[{"campaign_id": "25V-001", "recall_class": "safety", "models": "[Azimuth]"}]),
    _doc(campaigns=[{"campaign_id": "25V-001", "recall_class": "safety", "models": [""]}]),
    _doc(campaigns=[{"campaign_id": "25V-001", "recall_class": None, "models": ["Azimuth"]}]),
    _doc(campaigns=[{"campaign_id": "", "recall_class": "safety", "models": ["Azimuth"]}]),
    _doc(campaigns=[{"campaign_id": "25V-001", "recall_class": "safety", "models": ["Azimuth"]},
                    {"campaign_id": "25V-001", "recall_class": "safety", "models": ["Windrose"]}]),
    "not bytes",
])
def test_malformed_index_refused(raw):
    """One bad entry refuses the whole index, including entries that look fine."""
    assert _code(parse_index, raw, NOW_MS) == "RECALL_SOURCE_UNAVAILABLE"


def test_oversized_index_refused():
    assert _code(parse_index, b" " * (recall_link.MAX_INDEX_BYTES + 1), NOW_MS) == "RECALL_SOURCE_UNAVAILABLE"


def test_unconfigured_reader_refused():
    assert _code(check_recall_link, None, NOW_MS, "25V-001", RECALL_MODEL) == "RECALL_SOURCE_UNAVAILABLE"


@pytest.mark.parametrize("exc", [KeyError("NoSuchKey"), PermissionError("AccessDenied"), RuntimeError("throttled")])
def test_unreadable_index_refused(exc):
    """M-RL-3: any read failure fails closed; the reason never echoes the exception."""
    def read():
        raise exc
    with pytest.raises(RecallLinkRefused) as e:
        check_recall_link(read, NOW_MS, "25V-001", RECALL_MODEL)
    assert e.value.code == "RECALL_SOURCE_UNAVAILABLE" and str(exc) not in str(e.value)


def test_s3_reader_reads_the_one_key_bounded():
    calls = []

    class S3:
        def get_object(self, Bucket, Key):
            calls.append((Bucket, Key))
            return {"Body": io.BytesIO(b"x" * (recall_link.MAX_INDEX_BYTES + 10))}

    data = recall_link.s3_index_reader(S3(), "b", "k/index.json")()
    assert calls == [("b", "k/index.json")] and len(data) == recall_link.MAX_INDEX_BYTES + 1


def test_s3_reader_needs_bucket_and_key():
    with pytest.raises(RuntimeError):
        recall_link.s3_index_reader(object(), "", "k")


# ── create_campaign ──────────────────────────────────────────────────────────

def test_create_with_a_covered_recall_stores_the_link(deps):
    use_recall_model(deps)
    row = transitions.create_campaign(deps, OPERATOR_A, recall_body())
    assert row["recallCampaignId"] == "25V-001"
    assert deps.campaigns.item(campaignId="camp-1")["recallCampaignId"] == "25V-001"


@pytest.mark.parametrize("over,index,code", [
    ({"recallCampaignId": "25V-999"}, None, "RECALL_NOT_FOUND"),
    ({}, recall_index_bytes([{"campaign_id": "25V-001", "recall_class": "safety", "models": ["Windrose"]}]),
     "RECALL_MODEL_MISMATCH"),
    ({}, recall_index_bytes(computed_at_ms=NOW_MS - 27 * H_MS), "RECALL_SOURCE_UNAVAILABLE"),
    ({}, b"{", "RECALL_SOURCE_UNAVAILABLE"),
])
def test_create_refusals_write_nothing(deps, over, index, code):
    use_recall_model(deps, index=index)
    with pytest.raises(RecallLinkRefused) as e:
        transitions.create_campaign(deps, OPERATOR_A, recall_body(**over))
    assert e.value.code == code
    assert deps.campaigns.writes == []


def test_create_with_recall_and_no_index_reader_refused(deps):
    use_recall_model(deps)
    deps.read_recall_index = None
    with pytest.raises(RecallLinkRefused) as e:
        transitions.create_campaign(deps, OPERATOR_A, recall_body())
    assert e.value.code == "RECALL_SOURCE_UNAVAILABLE" and deps.campaigns.writes == []


def test_create_without_recall_never_reads_the_index(deps):
    def read():
        raise AssertionError("index read without a recall link")
    deps.read_recall_index = read
    row = transitions.create_campaign(deps, OPERATOR_A, campaign_body(softwareCampaignId="swc-1"))
    assert "recallCampaignId" not in row and row["softwareCampaignId"] == "swc-1"


def test_software_campaign_id_is_not_validated_against_the_index(deps):
    use_recall_model(deps)
    row = transitions.create_campaign(deps, OPERATOR_A, recall_body(softwareCampaignId="not-in-any-index"))
    assert row["softwareCampaignId"] == "not-in-any-index"


def test_bad_recall_id_is_refused_as_input_before_the_index(deps):
    def read():
        raise AssertionError("index read for an invalid id")
    deps.read_recall_index = read
    with pytest.raises(transitions.OtaRefused) as e:
        transitions.create_campaign(deps, OPERATOR_A, campaign_body(recallCampaignId="x" * 65))
    assert e.value.code == "INVALID_ID"


# ── through the API: 409 like the other state refusals ───────────────────────

@pytest.fixture
def _wired(monkeypatch, deps):
    monkeypatch.setattr(api, "_deps", deps)
    monkeypatch.delenv("OTA_CORS_ALLOWED_ORIGIN", raising=False)
    return deps


def _post(body):
    resp = api.handler(api_event("POST", f"{api.P}/campaigns", OPERATOR_A, body=body), None)
    return resp["statusCode"], json.loads(resp["body"])


def test_api_create_with_covered_recall_is_201(_wired):
    use_recall_model(_wired)
    status, body = _post(recall_body())
    assert status == 201, body


def test_api_create_refuses_model_mismatch(_wired):
    """M-RL-1 through the handler."""
    use_recall_model(_wired, index=recall_index_bytes(
        [{"campaign_id": "25V-001", "recall_class": "safety", "models": ["Windrose"]}]))
    status, body = _post(recall_body())
    assert (status, body["error"]) == (409, "RECALL_MODEL_MISMATCH")
    assert _wired.campaigns.writes == []


@pytest.mark.parametrize("index,rid,code", [
    (None, "25V-999", "RECALL_NOT_FOUND"),
    (recall_index_bytes(computed_at_ms=NOW_MS - 27 * H_MS), "25V-001", "RECALL_SOURCE_UNAVAILABLE"),
])
def test_api_recall_refusals_are_409(_wired, index, rid, code):
    use_recall_model(_wired, index=index)
    status, body = _post(recall_body(recallCampaignId=rid))
    assert (status, body["error"]) == (409, code)


def test_recall_codes_are_not_input_codes():
    assert not {"RECALL_SOURCE_UNAVAILABLE", "RECALL_NOT_FOUND", "RECALL_MODEL_MISMATCH"} & api._INPUT_CODES
